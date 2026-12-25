import asyncio
import json
import logging
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence
from pydantic import BaseModel, Field

import config
from context_engine.library_index import ContextLibrary
from models.meta import EntityEntry, atomic_write_text, load_entity_glossary, load_threads_ledger
from services.cache import hash_of, is_summary_stale
from services.llm import LLMRequest, TaskType, route_with_retry
from services.llm_usage import parse_model_info
from utils.template import render_template

logger = logging.getLogger(__name__)

SUMMARY_PROMPT_VERSION = "v2"


class TranscriptSummaryResponse(BaseModel):
    markdown_summary: str = Field(
        description="Dense, evidence-grounded Markdown summary following the requested section structure."
    )


def safe_entry_slug(entry_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", entry_id.replace(":", "_")).strip("._") or "entry"


def summary_history_dir(entry_id: str) -> Path:
    return Path(config.SUMMARIES_DIR) / "history" / safe_entry_slug(entry_id)


def _archive_existing_summary(entry_id: str, existing_path: Path, prev_model: str | None) -> Path | None:
    if not existing_path.exists():
        return None
    hist_dir = summary_history_dir(entry_id)
    hist_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    model_id, thinking, _ = parse_model_info(prev_model)
    tag = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{model_id}_{thinking}" if thinking else model_id).strip("-") or "prev"
    dest = hist_dir / f"{ts}_{tag}.md"
    counter = 1
    while dest.exists():
        dest = hist_dir / f"{ts}_{tag}_{counter}.md"
        counter += 1
    shutil.copy2(existing_path, dest)
    return dest


def _count_history_files(entry_id: str) -> int:
    hist_dir = summary_history_dir(entry_id)
    if not hist_dir.exists():
        return 0
    return sum(1 for p in hist_dir.glob("*.md") if p.is_file())


def _build_sanitized_glossary_guide() -> str | None:
    glossary_path = Path(config.META_DIR) / "entity_glossary.json"
    glossary = load_entity_glossary(glossary_path)
    if not glossary:
        return None
    sanitized = {}
    for k, v in glossary.items():
        if k == "known_non_persons":
            sanitized[k] = v
        elif isinstance(v, EntityEntry):
            sanitized[k] = {
                "canonical_name": v.canonical_name,
                "discord_handles": v.discord_handles,
                "fathom_names": v.fathom_names,
                "github_username": v.github_username,
                "transcript_aliases": v.transcript_aliases,
                "misheard_as": v.misheard_as,
                "role": v.role,
            }
    return "Entity Glossary (aliases for speaker disambiguation):\n" + json.dumps(sanitized, indent=2)


def _build_ec_threads_block() -> str | None:
    ledger = load_threads_ledger(Path(config.META_DIR) / "threads_ledger.json")
    if not ledger:
        return None
    lines = [
        f"- `{tid}` ({t.status}): {t.title}" + (f" — {t.summary[:160]}" if t.summary else "")
        for tid, t in sorted(ledger.items())
        if t.status in ("active", "paused")
    ]
    return "\n".join(lines) if lines else None


def _select_summary_candidates(
    lib: ContextLibrary,
    max_tier: str | None = None,
    since: str | None = None,
    older_than_days: int | None = None,
    now: datetime | None = None,
) -> list:
    transcripts = (
        lib.query(source_type="meeting_transcript", since=since, max_tier=max_tier)
        + lib.query(source_type="ec_transcript", since=since, max_tier=max_tier)
        + lib.query(source_type="discord_history", since=since, max_tier=max_tier)
    )
    transcripts.sort(key=lambda e: e.date, reverse=True)

    cutoff_str: str | None = None
    if older_than_days is not None:
        ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
        cutoff_str = (ref - timedelta(days=older_than_days)).strftime("%Y-%m-%d")

    selected = []
    for entry in transcripts:
        if entry.excluded or not entry.source_path:
            continue
        if cutoff_str is not None and entry.date >= cutoff_str:
            continue
        if not Path(entry.source_path).exists():
            continue
        selected.append(entry)
    return selected


def _is_summary_stale_fast(entry, source_path: Path) -> bool:
    """Metadata-only staleness check for fast UI previews without re-hashing source files."""
    summary_path = getattr(entry, "summary_path", None)
    if not summary_path:
        return True
    sum_p = Path(summary_path)
    if not sum_p.exists():
        return True
    summary_hash = getattr(entry, "summary_source_hash", None)
    content_hash = getattr(entry, "content_hash", None)
    if summary_hash and content_hash:
        return summary_hash != content_hash
    try:
        return sum_p.stat().st_mtime < source_path.stat().st_mtime
    except OSError:
        return True


def get_stale_summary_entries(
    lib: ContextLibrary,
    force: bool = False,
    max_tier: str | None = None,
    since: str | None = None,
    older_than_days: int | None = None,
    now: datetime | None = None,
    fast_check: bool = False,
) -> list:
    candidates = _select_summary_candidates(
        lib, max_tier=max_tier, since=since, older_than_days=older_than_days, now=now
    )
    if force:
        return candidates
    checker = _is_summary_stale_fast if fast_check else is_summary_stale
    return [e for e in candidates if checker(e, Path(e.source_path))]


def count_stale_summaries(
    lib: ContextLibrary,
    max_tier: str | None = None,
    since: str | None = None,
    older_than_days: int | None = None,
    force: bool = False,
    now: datetime | None = None,
    fast_check: bool = False,
) -> tuple[int, int]:
    """Returns (total_stale_entries, entries_requiring_llm_calls)."""
    stale = get_stale_summary_entries(
        lib,
        force=force,
        max_tier=max_tier,
        since=since,
        older_than_days=older_than_days,
        now=now,
        fast_check=fast_check,
    )
    llm_needed = 0
    for entry in stale:
        try:
            if Path(entry.source_path).stat().st_size >= 5000:
                llm_needed += 1
        except OSError:
            pass
    return len(stale), llm_needed


async def load_summary_guides() -> tuple[str | None, str | None, str | None]:
    guide_path = Path(config.META_DIR) / "guide_context.md"
    ec_guide_text = (
        (await asyncio.to_thread(guide_path.read_text, encoding="utf-8")).strip()
        if guide_path.exists()
        else None
    )
    non_ec_guide_text = await asyncio.to_thread(_build_sanitized_glossary_guide)
    ec_threads_block = await asyncio.to_thread(_build_ec_threads_block)
    return ec_guide_text, non_ec_guide_text, ec_threads_block


async def summarize_single_entry(
    lib: ContextLibrary,
    entry,
    *,
    model_override: str | None = None,
    thinking_level: str | None = None,
    service_tier: str = "standard",
    usage_tag: str = "transcript_summary",
    archive_previous: bool = True,
    bypass_small: bool = True,
    ec_guide_text: str | None = None,
    non_ec_guide_text: str | None = None,
    ec_threads_block: str | None = None,
    guides_loaded: bool = False,
    max_attempts: int | None = None,
    backoff_schedule: Sequence[float] | None = None,
    retry_cb: Callable[[int, int, float, Exception], Awaitable[None]] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> tuple[Path, dict[str, Any]]:
    source_p = Path(entry.source_path)
    if not source_p.exists():
        raise FileNotFoundError(f"Source file missing for {entry.id}: {source_p}")

    if not guides_loaded:
        ec_guide_text, non_ec_guide_text, ec_threads_block = await load_summary_guides()

    summaries_dir = Path(config.SUMMARIES_DIR)
    summaries_dir.mkdir(parents=True, exist_ok=True)

    source_text = await asyncio.to_thread(source_p.read_text, encoding="utf-8")
    source_bytes = len(source_text.encode("utf-8"))
    now_iso = datetime.now(timezone.utc).isoformat()

    used_llm = False
    in_tok: int | None = None
    out_tok: int | None = None
    cost_usd: float | None = None
    prompt_ver: str | None = None

    if bypass_small and source_bytes < 5000:
        logger.info(f"  -> Bypassing LLM (Size: {source_bytes} bytes). Using raw logs.")
        model_used = "bypass (low-volume raw log)"
        model_id, eff_thinking, eff_tier = "bypass", None, "bypass"
        if "*No messages found for this period.*" in source_text:
            response_content = "> **Note:** No activity recorded for this period."
        else:
            response_content = (
                "> **Note:** Insufficient activity to warrant AI summarization "
                "(volume below 5KB threshold). Direct logs included below.\n\n"
                f"```text\n{source_text.strip()}\n```\n"
            )
    else:
        is_ec = entry.audience_tier == "ec"
        is_discord = entry.source_type == "discord_history"
        guide_for_entry = ec_guide_text if is_ec else non_ec_guide_text
        threads_for_entry = ec_threads_block if is_ec else None
        system_prompt = render_template(
            "prompts/transcript_summary.j2",
            is_discord=is_discord,
            source_type=entry.source_type,
            category_tag=entry.category_tag,
            confidentiality_note=entry.confidentiality_note,
            guide_text=guide_for_entry,
            threads_block=threads_for_entry,
        )

        req = LLMRequest(
            task_type=TaskType.STRONG.value,
            prompt=f"Title: {entry.title}\nDate: {entry.date}\nCategory: {entry.category_tag}\n\n{source_text}",
            system=system_prompt,
            response_schema=TranscriptSummaryResponse.model_json_schema(),
            thinking_level=thinking_level,
            model_override=model_override,
            service_tier=service_tier,
            usage_tag=usage_tag,
            entry_id=entry.id,
        )

        retry_kwargs: dict[str, Any] = {}
        if max_attempts is not None:
            retry_kwargs["max_attempts"] = max_attempts
        if backoff_schedule is not None:
            retry_kwargs["backoff_schedule"] = backoff_schedule
        if retry_cb is not None:
            retry_kwargs["retry_cb"] = retry_cb
        if cancel_event is not None:
            retry_kwargs["cancel_event"] = cancel_event

        response = await route_with_retry(req, **retry_kwargs) if retry_kwargs else await route_with_retry(req)
        used_llm = True
        prompt_ver = SUMMARY_PROMPT_VERSION
        model_used = response.model_used

        raw_in = getattr(response, "input_tokens", None)
        raw_out = getattr(response, "output_tokens", None)
        raw_cost = getattr(response, "estimated_cost_usd", None)
        in_tok = raw_in if isinstance(raw_in, int) else None
        out_tok = raw_out if isinstance(raw_out, int) else None
        cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) else None

        parsed_id, parsed_think, parsed_tier = parse_model_info(model_used)
        raw_mid = getattr(response, "model_id", None)
        raw_think = getattr(response, "thinking_level", None)
        raw_tier = getattr(response, "service_tier", None)
        model_id = raw_mid if isinstance(raw_mid, str) and raw_mid else parsed_id
        eff_thinking = raw_think if isinstance(raw_think, str) and raw_think else parsed_think
        eff_tier = raw_tier if isinstance(raw_tier, str) and raw_tier else parsed_tier

        logger.info(f"  -> Completed via {model_used} (in={in_tok}, out={out_tok}, est=${cost_usd or 0:.4f})")
        try:
            response_content = TranscriptSummaryResponse.model_validate_json(response.content).markdown_summary
        except Exception as e:
            logger.error(f"Failed to parse TranscriptSummaryResponse JSON: {e}")
            response_content = response.content

    fm_lines = [
        "---",
        f"date_generated: {now_iso}",
        f"model_used: {model_used}",
        f"model_id: {model_id}",
    ]
    if eff_thinking:
        fm_lines.append(f"thinking_level: {eff_thinking}")
    fm_lines.append(f"service_tier: {eff_tier}")
    if prompt_ver:
        fm_lines.append(f"prompt_version: {prompt_ver}")
    fm_lines.extend([
        f"source_id: {entry.id}",
        f"source_date: {entry.date}",
        f"audience_tier: {entry.audience_tier}",
    ])
    if in_tok is not None:
        fm_lines.append(f"input_tokens: {in_tok}")
    if out_tok is not None:
        fm_lines.append(f"output_tokens: {out_tok}")
    if cost_usd is not None:
        fm_lines.append(f"estimated_cost_usd: {cost_usd:.6f}")
    fm_lines.append("---\n\n")
    final_content = "\n".join(fm_lines) + response_content

    summary_filename = f"summary_{entry.id.replace(':', '_')}.md"
    summary_p = summaries_dir / summary_filename

    archived_path = None
    if archive_previous and summary_p.exists():
        archived_path = await asyncio.to_thread(_archive_existing_summary, entry.id, summary_p, entry.summary_model)

    await asyncio.to_thread(atomic_write_text, summary_p, final_content)
    source_hash = await asyncio.to_thread(hash_of, source_p)
    hist_count = await asyncio.to_thread(_count_history_files, entry.id)

    await asyncio.to_thread(
        lib.add_or_update,
        entry.id,
        summary_path=str(summary_p),
        summary_source_hash=source_hash,
        summary_date=now_iso,
        summary_model=model_used,
        summary_model_id=model_id,
        summary_thinking_level=eff_thinking,
        summary_service_tier=eff_tier,
        summary_prompt_version=prompt_ver,
        summary_input_tokens=in_tok,
        summary_output_tokens=out_tok,
        summary_cost_usd=cost_usd,
        summary_history_count=hist_count,
        content_hash=source_hash,
    )
    return summary_p, {
        "entry_id": entry.id,
        "used_llm": used_llm,
        "model_used": model_used,
        "model_id": model_id,
        "thinking_level": eff_thinking,
        "service_tier": eff_tier,
        "prompt_version": prompt_ver,
        "input_tokens": in_tok or 0,
        "output_tokens": out_tok or 0,
        "cost_usd": cost_usd or 0.0,
        "archived_previous": str(archived_path) if archived_path else None,
        "history_count": hist_count,
    }


async def summarize_stale_transcripts(
    lib: ContextLibrary,
    force: bool = False,
    max_items: int | None = None,
    delay_seconds: float = 0.0,
    max_tier: str | None = None,
    since: str | None = None,
    older_than_days: int | None = None,
    progress_cb: Callable[[int, int, str], Awaitable[None]] | None = None,
) -> int:
    stale_entries = await asyncio.to_thread(
        get_stale_summary_entries,
        lib,
        force,
        max_tier,
        since,
        older_than_days,
    )
    if not stale_entries:
        return 0

    ec_guide_text, non_ec_guide_text, ec_threads_block = await load_summary_guides()

    summarized_count = 0
    llm_calls = 0
    total_stale = len(stale_entries)

    for idx, entry in enumerate(stale_entries, start=1):
        if max_items is not None and llm_calls >= max_items:
            logger.info(f"Reached --limit {max_items} LLM calls for this run; stopping cleanly.")
            break

        source_p = Path(entry.source_path)
        if not source_p.exists():
            continue

        if progress_cb:
            await progress_cb(idx, total_stale, entry.title)

        logger.info(f"Summarizing: {entry.title} ({entry.date})")
        if delay_seconds > 0 and llm_calls > 0 and source_p.stat().st_size >= 5000:
            await asyncio.sleep(delay_seconds)

        _, meta = await summarize_single_entry(
            lib,
            entry,
            usage_tag="transcript_summary",
            archive_previous=True,
            ec_guide_text=ec_guide_text,
            non_ec_guide_text=non_ec_guide_text,
            ec_threads_block=ec_threads_block,
            guides_loaded=True,
        )
        if meta["used_llm"]:
            llm_calls += 1
        summarized_count += 1

    return summarized_count
