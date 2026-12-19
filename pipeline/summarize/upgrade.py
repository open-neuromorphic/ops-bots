import asyncio
from collections import deque
import difflib
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

import config
from context_engine.library_index import ContextLibrary
from models.library import LibraryEntry
from pipeline.summarize.transcript import (
    SUMMARY_PROMPT_VERSION,
    _is_summary_stale_fast,
    load_summary_guides,
    summarize_single_entry,
    summary_history_dir,
)
from services.llm import GeminiAPIError, LLMRequestCancelled, _sleep_cancellable
from services.llm_usage import (
    MODEL_PRICING_PER_1M,
    estimate_cost_usd,
    model_quality_rank,
    parse_model_info,
    summarize_monthly_usage,
)

logger = logging.getLogger(__name__)

SUMMARIZABLE_TYPES = ("ec_transcript", "meeting_transcript", "discord_history")
SMALL_BYPASS_BYTES = 5000

FLEX_MAX_ATTEMPTS = 4
FLEX_BACKOFF_SCHEDULE: tuple[float, ...] = (20.0, 45.0, 90.0)
FLEX_MAX_PASSES = 2
FLEX_REQUEUE_COOLDOWN_SECONDS = 45.0
STANDARD_MAX_ATTEMPTS = 3
STANDARD_BACKOFF_SCHEDULE: tuple[float, ...] = (5.0, 12.0)
CONSECUTIVE_OUTAGE_ABORT_LIMIT = 3

UPGRADE_MODEL_CATALOG: list[dict[str, Any]] = [
    {"id": "gemini-4-neon", "label": "Gemini 4 Neon (Best Analytical)", "thinking_levels": ["low", "medium", "high", "xhigh"]},
    {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen (Balanced)", "thinking_levels": ["low", "medium", "high", "xhigh"]},
    {"id": "gemini-4-carbon", "label": "Gemini 4 Carbon (Frontier)", "thinking_levels": ["low", "medium", "high", "xhigh"]},
    {"id": "gemini-3.8-flash", "label": "Gemini 3.8 Flash", "thinking_levels": ["low", "medium", "high"]},
    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite (Economy)", "thinking_levels": ["minimal", "low", "medium", "high"]},
]

_EXPECTED_OUTPUT_TOKENS: dict[str, int] = {
    "minimal": 1200,
    "low": 2200,
    "medium": 4000,
    "high": 7500,
    "xhigh": 14000,
}


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    normalized = text.replace("\r\n", "\n")
    if normalized.startswith("---\n"):
        parts = normalized.split("---\n", 2)
        if len(parts) == 3:
            meta: dict[str, str] = {}
            for line in parts[1].splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            return meta, parts[2].strip()
    return {}, normalized.strip()


def _estimate_guide_tokens() -> int:
    guide_p = Path(config.META_DIR) / "guide_context.md"
    try:
        if guide_p.exists():
            return max(800, guide_p.stat().st_size // 4)
    except OSError:
        pass
    return 2500


def _is_hard_gemini_error(e: GeminiAPIError) -> bool:
    if e.status in (400, 401, 403) or e.is_daily_quota:
        return True
    if e.status == 429 and "limit: 0" in (e.message or "").lower():
        return True
    return False


def _short_error_reason(e: Exception) -> str:
    if isinstance(e, GeminiAPIError):
        return f"HTTP {e.status}"
    return type(e).__name__


def resolve_target_profile(entry: LibraryEntry) -> dict[str, str] | None:
    """Returns recommended target {model, thinking_level, service_tier} for an entry, or None if skipped."""
    if entry.excluded or entry.category_tag in set(config.LLM_UPGRADE_SKIP_CATEGORIES):
        return None
    policy = config.LLM_UPGRADE_POLICY or config.DEFAULT_LLM_UPGRADE_POLICY
    for key in (entry.source_type, entry.category_tag, entry.audience_tier):
        if key in policy:
            raw = policy[key]
            return {
                "model": raw.get("model", "gemini-4-hydrogen"),
                "thinking_level": raw.get("thinking_level", "medium"),
                "service_tier": raw.get("service_tier", config.LLM_UPGRADE_DEFAULT_SERVICE_TIER),
            }
    return {
        "model": "gemini-4-hydrogen",
        "thinking_level": "medium",
        "service_tier": config.LLM_UPGRADE_DEFAULT_SERVICE_TIER,
    }


def estimate_entry_upgrade(
    size_bytes: int,
    target_model: str,
    target_thinking: str,
    service_tier: str = "standard",
    guide_tokens: int = 2500,
) -> dict[str, Any]:
    est_input = max(200, (size_bytes // 4) + guide_tokens + 600)
    est_output = _EXPECTED_OUTPUT_TOKENS.get((target_thinking or "medium").lower(), 4000)
    est_cost = estimate_cost_usd(target_model, est_input, est_output, service_tier)
    return {
        "est_input_tokens": est_input,
        "est_output_tokens": est_output,
        "est_cost_usd": round(est_cost, 4),
    }


def _compute_roi_score(
    entry: LibraryEntry,
    status: str,
    current_rank: int,
    target_rank: int,
    prompt_outdated: bool = False,
) -> int:
    if entry.source_type == "ec_transcript" or entry.category_tag in ("leadership", "fellows"):
        base = 100
    elif entry.category_tag in ("onr-meeting", "research-reviewers"):
        base = 80
    elif entry.source_type == "meeting_transcript" or entry.category_tag in ("tech-contributors", "content-development"):
        base = 55
    else:
        base = 30
    gap_bonus = max(0, target_rank - current_rank) + (10 if prompt_outdated else 0)
    status_bonus = 25 if status in ("missing", "stale") else (15 if status == "upgradeable" else 0)
    return base + gap_bonus + status_bonus


def list_summary_history(entry_id: str) -> list[dict[str, Any]]:
    hist_dir = summary_history_dir(entry_id)
    if not hist_dir.exists():
        return []
    snapshots: list[dict[str, Any]] = []
    for p in sorted(hist_dir.glob("*.md"), reverse=True):
        if not p.is_file():
            continue
        try:
            st = p.stat()
            meta, _ = _parse_frontmatter(p.read_text(encoding="utf-8", errors="ignore")[:1200])
            snapshots.append({
                "filename": p.name,
                "size_bytes": st.st_size,
                "mtime": st.st_mtime,
                "model_used": meta.get("model_used"),
                "date_generated": meta.get("date_generated"),
                "service_tier": meta.get("service_tier"),
                "prompt_version": meta.get("prompt_version") or "v1",
            })
        except OSError:
            continue
    return snapshots


def build_library_inventory(lib: ContextLibrary) -> dict[str, Any]:
    guide_tokens = _estimate_guide_tokens()
    entries: list[LibraryEntry] = []
    for stype in SUMMARIZABLE_TYPES:
        entries.extend(lib.query(source_type=stype))
    entries.sort(key=lambda e: (e.date, e.id), reverse=True)

    counts = {"total": 0, "missing": 0, "stale": 0, "upgradeable": 0, "current": 0, "bypass": 0}
    models_present: dict[str, int] = {}
    items: list[dict[str, Any]] = []

    for entry in entries:
        if entry.excluded or not entry.source_path:
            continue
        source_p = Path(entry.source_path)
        if not source_p.exists():
            continue
        try:
            size_bytes = source_p.stat().st_size
        except OSError:
            continue

        parsed_id, parsed_think, parsed_tier = parse_model_info(entry.summary_model)
        cur_model_id = entry.summary_model_id or parsed_id
        cur_thinking = entry.summary_thinking_level or parsed_think
        cur_tier = entry.summary_service_tier or parsed_tier
        cur_rank = model_quality_rank(cur_model_id, cur_thinking)

        target = resolve_target_profile(entry)
        target_rank = model_quality_rank(target["model"], target["thinking_level"]) if target else 0

        has_summary_file = bool(entry.summary_path and Path(entry.summary_path).exists())
        cur_prompt_ver = entry.summary_prompt_version or ("v1" if has_summary_file and cur_model_id != "bypass" else None)
        model_behind = target is not None and cur_rank < target_rank
        prompt_behind = target is not None and cur_prompt_ver is not None and cur_prompt_ver != SUMMARY_PROMPT_VERSION
        upgrade_reason: str | None = None

        if size_bytes < SMALL_BYPASS_BYTES:
            status = "bypass"
        elif not has_summary_file:
            status = "missing"
            upgrade_reason = "missing"
        elif _is_summary_stale_fast(entry, source_p):
            status = "stale"
            upgrade_reason = "stale"
        elif model_behind or prompt_behind:
            status = "upgradeable"
            if model_behind and prompt_behind:
                upgrade_reason = "model+prompt"
            elif model_behind:
                upgrade_reason = "model"
            else:
                upgrade_reason = "prompt"
        else:
            status = "current"

        counts["total"] += 1
        counts[status] += 1
        model_bucket = cur_model_id if status != "missing" else "none"
        models_present[model_bucket] = models_present.get(model_bucket, 0) + 1

        eff_target = target or {
            "model": "gemini-4-hydrogen",
            "thinking_level": "medium",
            "service_tier": config.LLM_UPGRADE_DEFAULT_SERVICE_TIER,
        }
        est = estimate_entry_upgrade(
            size_bytes=size_bytes,
            target_model=eff_target["model"],
            target_thinking=eff_target["thinking_level"],
            service_tier=eff_target["service_tier"],
            guide_tokens=guide_tokens,
        )
        history = list_summary_history(entry.id)
        roi_score = _compute_roi_score(entry, status, cur_rank, target_rank, prompt_outdated=prompt_behind)

        items.append({
            "id": entry.id,
            "title": entry.title,
            "date": entry.date,
            "source_type": entry.source_type,
            "category_tag": entry.category_tag,
            "audience_tier": entry.audience_tier,
            "size_bytes": size_bytes,
            "est_source_tokens": max(1, size_bytes // 4),
            "status": status,
            "upgrade_reason": upgrade_reason,
            "summary_date": entry.summary_date,
            "summary_model": entry.summary_model,
            "summary_model_id": cur_model_id,
            "summary_thinking_level": cur_thinking,
            "summary_service_tier": cur_tier,
            "summary_prompt_version": cur_prompt_ver,
            "target_prompt_version": SUMMARY_PROMPT_VERSION,
            "summary_cost_usd": entry.summary_cost_usd,
            "current_rank": cur_rank,
            "target_model": eff_target["model"],
            "target_thinking": eff_target["thinking_level"],
            "target_service_tier": eff_target["service_tier"],
            "target_rank": target_rank,
            "est_upgrade_cost_usd": 0.0 if status == "bypass" else est["est_cost_usd"],
            "roi_score": roi_score,
            "history_count": len(history),
        })

    pricing_table = {
        m: {
            "standard_in": r[0],
            "standard_out": r[1],
            "flex_in": round(r[0] * 0.5, 4),
            "flex_out": round(r[1] * 0.5, 4),
        }
        for m, r in MODEL_PRICING_PER_1M.items()
    }
    return {
        "counts": counts,
        "models_present": models_present,
        "usage": summarize_monthly_usage(),
        "items": items,
        "upgrade_models": UPGRADE_MODEL_CATALOG,
        "pricing": pricing_table,
        "guide_tokens": guide_tokens,
        "prompt_version": SUMMARY_PROMPT_VERSION,
    }


def get_entry_detail(
    lib: ContextLibrary,
    entry_id: str,
    compare_file: str | None = None,
) -> dict[str, Any]:
    entry = lib.get(entry_id)
    if not entry:
        raise KeyError(f"Library entry not found: {entry_id}")

    current_summary = ""
    if entry.summary_path and Path(entry.summary_path).exists():
        current_summary = Path(entry.summary_path).read_text(encoding="utf-8", errors="ignore")

    source_excerpt = ""
    source_size = 0
    if entry.source_path and Path(entry.source_path).exists():
        sp = Path(entry.source_path)
        source_size = sp.stat().st_size
        raw_src = sp.read_text(encoding="utf-8", errors="ignore")
        source_excerpt = raw_src[:6000] + ("\n... [truncated]" if len(raw_src) > 6000 else "")

    history = list_summary_history(entry.id)
    previous_summary = ""
    selected_history = None
    hist_dir = summary_history_dir(entry.id)

    target_file = compare_file or (history[0]["filename"] if history else None)
    if target_file:
        if Path(target_file).name != target_file or "/" in target_file or "\\" in target_file:
            raise ValueError("Invalid compare_file path.")
        if hist_dir.exists():
            cand = (hist_dir / target_file).resolve()
            if cand.is_relative_to(hist_dir.resolve()) and cand.is_file():
                previous_summary = cand.read_text(encoding="utf-8", errors="ignore")
                selected_history = target_file

    cur_meta, cur_body = _parse_frontmatter(current_summary)
    _, prev_body = _parse_frontmatter(previous_summary)

    diff_text = ""
    if prev_body and cur_body:
        diff_lines = list(
            difflib.unified_diff(
                prev_body.splitlines(),
                cur_body.splitlines(),
                fromfile=f"previous/{selected_history}",
                tofile="current",
                lineterm="",
                n=2,
            )
        )
        diff_text = "\n".join(diff_lines)

    parsed_id, parsed_think, parsed_tier = parse_model_info(entry.summary_model)
    return {
        "entry": entry.model_dump(exclude_none=True),
        "summary_model_id": entry.summary_model_id or parsed_id,
        "summary_thinking_level": entry.summary_thinking_level or parsed_think,
        "summary_service_tier": entry.summary_service_tier or parsed_tier,
        "summary_prompt_version": entry.summary_prompt_version or cur_meta.get("prompt_version") or "v1",
        "source_size_bytes": source_size,
        "current_summary": current_summary,
        "current_summary_body": cur_body,
        "previous_summary": previous_summary,
        "previous_summary_body": prev_body,
        "selected_history": selected_history,
        "history": history,
        "unified_diff": diff_text,
        "source_excerpt": source_excerpt,
    }


async def upgrade_entries(
    lib: ContextLibrary,
    entry_ids: list[str],
    *,
    model_override: str | None = None,
    thinking_level: str | None = None,
    service_tier: str | None = None,
    max_budget_usd: float | None = None,
    dry_run: bool = False,
    bypass_small: bool = True,
    progress_cb: Callable[[int, int, str, str], Awaitable[None]] | None = None,
    event_cb: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    cancel_event: asyncio.Event | None = None,
    flex_requeue_cooldown: float = FLEX_REQUEUE_COOLDOWN_SECONDS,
) -> dict[str, Any]:
    usage_before = await asyncio.to_thread(summarize_monthly_usage)
    monthly_remaining = float(usage_before["upgrade_budget_remaining_usd"])
    effective_cap = monthly_remaining if max_budget_usd is None else min(monthly_remaining, float(max_budget_usd))
    guide_tokens = await asyncio.to_thread(_estimate_guide_tokens)
    ec_guide_text, non_ec_guide_text, ec_threads_block = (None, None, None)
    if not dry_run:
        ec_guide_text, non_ec_guide_text, ec_threads_block = await load_summary_guides()

    async def _emit(evt: dict[str, Any]) -> None:
        if event_cb:
            await event_cb(evt)

    results: list[dict[str, Any]] = []
    spent_usd = 0.0
    estimated_total = 0.0
    stopped_reason: str | None = None
    total = len(entry_ids)
    finished_count = 0
    consecutive_outage_failures = 0

    work_queue: deque[tuple[str, int]] = deque((eid, 1) for eid in entry_ids)

    while work_queue:
        if cancel_event and cancel_event.is_set():
            stopped_reason = "cancelled"
            break

        eid, pass_num = work_queue.popleft()
        entry = lib.get(eid)
        if not entry or not entry.source_path or not Path(entry.source_path).exists():
            finished_count += 1
            results.append({"entry_id": eid, "status": "skipped", "reason": "missing_source"})
            await _emit({"type": "skipped", "entry_id": eid, "reason": "missing_source", "completed": finished_count, "total": total})
            continue

        size_bytes = Path(entry.source_path).stat().st_size
        if bypass_small and size_bytes < SMALL_BYPASS_BYTES:
            finished_count += 1
            results.append({"entry_id": eid, "status": "skipped", "reason": "below_5kb_threshold"})
            await _emit({"type": "skipped", "entry_id": eid, "reason": "below_5kb_threshold", "completed": finished_count, "total": total})
            continue

        target = resolve_target_profile(entry) or {
            "model": "gemini-4-hydrogen",
            "thinking_level": "medium",
            "service_tier": config.LLM_UPGRADE_DEFAULT_SERVICE_TIER,
        }
        chosen_model = model_override or target["model"]
        chosen_thinking = thinking_level or target["thinking_level"]
        chosen_tier = service_tier or target["service_tier"]
        is_flex = chosen_tier == "flex"

        est = estimate_entry_upgrade(size_bytes, chosen_model, chosen_thinking, chosen_tier, guide_tokens)
        est_cost = est["est_cost_usd"]

        if (spent_usd + est_cost) > effective_cap + 1e-6:
            stopped_reason = f"budget_cap_reached (remaining ${max(0.0, effective_cap - spent_usd):.4f} < est ${est_cost:.4f})"
            results.append({"entry_id": eid, "status": "skipped", "reason": stopped_reason, "est_cost_usd": est_cost})
            await _emit({"type": "skipped", "entry_id": eid, "reason": stopped_reason, "completed": finished_count, "total": total})
            break

        if pass_num == 1:
            estimated_total += est_cost

        if dry_run:
            results.append({
                "entry_id": eid,
                "title": entry.title,
                "status": "planned",
                "model": chosen_model,
                "thinking_level": chosen_thinking,
                "service_tier": chosen_tier,
                "est_cost_usd": est_cost,
            })
            continue

        profile_desc = f"{chosen_model} ({chosen_thinking}, {chosen_tier})" + (f" [pass {pass_num}]" if pass_num > 1 else "")
        display_idx = min(total, finished_count + 1)
        if progress_cb:
            await progress_cb(display_idx, total, entry.title, profile_desc)
        await _emit({
            "type": "start",
            "entry_id": eid,
            "title": entry.title,
            "profile": profile_desc,
            "pass_num": pass_num,
            "index": display_idx,
            "completed": finished_count,
            "total": total,
            "queued": len(work_queue),
        })

        async def _on_retry(attempt: int, max_att: int, wait_s: float, err: Exception) -> None:
            await _emit({
                "type": "retry",
                "entry_id": eid,
                "title": entry.title,
                "attempt": attempt,
                "max_attempts": max_att,
                "wait_seconds": round(wait_s, 1),
                "reason": _short_error_reason(err),
                "service_tier": chosen_tier,
                "completed": finished_count,
                "total": total,
            })

        try:
            _, meta = await summarize_single_entry(
                lib,
                entry,
                model_override=chosen_model,
                thinking_level=chosen_thinking,
                service_tier=chosen_tier,
                usage_tag="summary_upgrade",
                archive_previous=True,
                bypass_small=bypass_small,
                ec_guide_text=ec_guide_text,
                non_ec_guide_text=non_ec_guide_text,
                ec_threads_block=ec_threads_block,
                guides_loaded=True,
                max_attempts=FLEX_MAX_ATTEMPTS if is_flex else STANDARD_MAX_ATTEMPTS,
                backoff_schedule=FLEX_BACKOFF_SCHEDULE if is_flex else STANDARD_BACKOFF_SCHEDULE,
                retry_cb=_on_retry,
                cancel_event=cancel_event,
            )
            spent_usd += float(meta["cost_usd"])
            finished_count += 1
            consecutive_outage_failures = 0
            item_res = {"entry_id": eid, "title": entry.title, "status": "upgraded", **meta}
            results.append(item_res)
            await _emit({
                "type": "upgraded",
                "entry_id": eid,
                "title": entry.title,
                "completed": finished_count,
                "total": total,
                "spent_usd": round(spent_usd, 4),
                "meta": meta,
            })
        except LLMRequestCancelled:
            stopped_reason = "cancelled"
            break
        except GeminiAPIError as e:
            is_hard = _is_hard_gemini_error(e)
            is_transient_flex = is_flex and not is_hard and e.status in (429, 500, 502, 503, 504)
            if is_transient_flex and pass_num < FLEX_MAX_PASSES:
                work_queue.append((eid, pass_num + 1))
                await _emit({
                    "type": "requeue",
                    "entry_id": eid,
                    "title": entry.title,
                    "next_pass": pass_num + 1,
                    "max_passes": FLEX_MAX_PASSES,
                    "cooldown_seconds": round(flex_requeue_cooldown, 1),
                    "reason": _short_error_reason(e),
                    "queued": len(work_queue),
                    "completed": finished_count,
                    "total": total,
                })
                if await _sleep_cancellable(flex_requeue_cooldown, cancel_event):
                    stopped_reason = "cancelled"
                    break
                continue

            err_detail = str(e)
            if is_flex and e.status == 503:
                err_detail += " — Flex remained congested after retries & requeue; retry later or switch Tier to 'standard'."
            finished_count += 1
            results.append({"entry_id": eid, "title": entry.title, "status": "failed", "error": err_detail})
            await _emit({
                "type": "failed",
                "entry_id": eid,
                "title": entry.title,
                "error": err_detail,
                "completed": finished_count,
                "total": total,
            })

            if is_hard:
                stopped_reason = f"gemini_api_error: {err_detail}"
                break
            consecutive_outage_failures += 1
            if consecutive_outage_failures >= CONSECUTIVE_OUTAGE_ABORT_LIMIT:
                stopped_reason = (
                    f"sustained_outage: {consecutive_outage_failures} consecutive items failed ({_short_error_reason(e)}); "
                    "try again later or switch Tier to 'standard'."
                )
                break
        except Exception as e:
            logger.exception(f"Failed upgrading {eid}: {e}")
            is_timeout = isinstance(e, asyncio.TimeoutError)
            if is_flex and is_timeout and pass_num < FLEX_MAX_PASSES:
                work_queue.append((eid, pass_num + 1))
                await _emit({
                    "type": "requeue",
                    "entry_id": eid,
                    "title": entry.title,
                    "next_pass": pass_num + 1,
                    "max_passes": FLEX_MAX_PASSES,
                    "cooldown_seconds": round(flex_requeue_cooldown, 1),
                    "reason": "Timeout",
                    "queued": len(work_queue),
                    "completed": finished_count,
                    "total": total,
                })
                if await _sleep_cancellable(flex_requeue_cooldown, cancel_event):
                    stopped_reason = "cancelled"
                    break
                continue

            finished_count += 1
            results.append({"entry_id": eid, "title": entry.title, "status": "failed", "error": str(e)})
            await _emit({
                "type": "failed",
                "entry_id": eid,
                "title": entry.title,
                "error": str(e),
                "completed": finished_count,
                "total": total,
            })
            if is_timeout:
                consecutive_outage_failures += 1
                if consecutive_outage_failures >= CONSECUTIVE_OUTAGE_ABORT_LIMIT:
                    stopped_reason = f"sustained_outage: {consecutive_outage_failures} consecutive timeouts."
                    break

    return {
        "dry_run": dry_run,
        "requested": total,
        "upgraded": sum(1 for r in results if r["status"] == "upgraded"),
        "planned": sum(1 for r in results if r["status"] == "planned"),
        "skipped": sum(1 for r in results if r["status"] == "skipped"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
        "failed_ids": [r["entry_id"] for r in results if r["status"] == "failed"],
        "spent_usd": round(spent_usd, 4),
        "estimated_total_usd": round(estimated_total, 4),
        "stopped_reason": stopped_reason,
        "usage": await asyncio.to_thread(summarize_monthly_usage),
        "results": results,
    }
