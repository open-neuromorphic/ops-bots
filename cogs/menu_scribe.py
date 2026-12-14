import asyncio
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from context_engine.builder import build_bundle
from context_engine.library_index import ContextLibrary
from models.fireflies import FirefliesAlertState, FirefliesOverride, FirefliesPendingRegistry
from models.meta import ThreadEntry, ThreadHistoryNote, load_threads_ledger
from models.requests import ContextBuildRequest
from ops.sync_sources import sync_all_sources
from pipeline.ingest.fireflies import (
    alert_store,
    fetch_quota,
    list_prune_candidates,
    pending_store,
    prune_recordings,
    sync_fireflies,
)
from pipeline.ingest.sync_manager import (
    get_sync_status_async,
    is_sync_fresh_state,
    library_sync_lock,
    record_fireflies_sync_async,
    run_full_library_sync,
)
from pipeline.summarize.guide import build_guide_context, ensure_guide_fresh, is_guide_stale
from pipeline.summarize.monthly_digest import run_monthly_digest
from pipeline.summarize.transcript import count_stale_summaries, summarize_stale_transcripts
from services.entity_lookup import get_unmapped_entities
from utils.checks import get_user_max_tier, require_clearance
from utils.discord_utils import report_error, resolve_text_channel
from utils.menu_framework import (
    ButtonSpec,
    MenuButton,
    MenuSession,
    ScreenSpec,
    WorkspaceProgress,
    append_status_banner,
    defer_workspace,
    dm_workspace_artifact,
    prepare_workspace_attachment,
    render_guide_screen,
    render_screen,
    session_store,
    update_menu_message,
)
from utils.time_utils import parse_since_utc

logger = logging.getLogger(__name__)

SYNC_FRESHNESS_MINUTES = 20

SCRIBE_GUIDES: dict[str, tuple[str, str]] = {
    "MAIN": (
        "Scribe Home Dashboard",
        "- **📦 Build Bundle:** One-click context exporter. Automatically checks sync freshness (20m window), updates the Context Guide if needed, summarizes any stale sources *within your selected tier/window*, and attaches the XML bundle right here.\n"
        "- **📜 Monthly Digests:** Generates an executive Markdown digest for a chosen month and queues proposed `threads_ledger.json` updates into **⚖️ Review Queue**.\n"
        "- **⚖️ Review Queue:** Human-in-the-loop gate where you accept, reject, or skip AI-proposed ledger updates.\n"
        "- **🔄 Sync Sources Now:** Immediately pulls recent Discord logs, Fireflies transcripts, GitHub snapshot docs, and refreshes `library.json` (also runs automatically every 24h).\n"
        "- **🎙️ Fireflies:** Inspect cloud quota, classify unclassified meetings, and safely prune SHA-256 verified recordings.\n"
        "- **⚙️ Maintenance:** Manual overrides (`Rebuild Guide`, `Summarize All Stale`, `Flush Caches`, unmapped aliases).",
    ),
    "BUNDLES": (
        "Build Context Bundle",
        "- **Profile:** `Compact` uses AI summaries for every source; `Hybrid` uses full raw logs for the last 30 days and summaries for older entries; `Full` includes raw logs everywhere (no LLM summarization required).\n"
        "- **Tier:** `EC` includes everything; `ONR Dev` excludes EC-only transcripts/channels and private glossary notes; `Volunteer` restricts to volunteer/public sources.\n"
        "- **Window:** Limits Discord logs, transcripts, and GitHub activity to `30d`, `90d`, or `All Time`.\n"
        "- **Sync Mode:** `Auto (20m)` skips re-pulling external APIs if a full sync ran within 20 minutes; toggle `Force Re-Sync` if you just posted messages you need right now.\n"
        "- **Attachments:** Bundles attach right in this workspace (gzip-compressed to `.xml.gz` if >19 MB) with a **📩 Also DM Me** option.",
    ),
    "DIGESTS": (
        "Monthly Digests & Review Proposals",
        "- **What it does:** Summarizes a month of `EC Meetings` (+ 30d GitHub activity), `All Meetings`, or `#leadership` into an executive Markdown brief (`artifacts/digests/`) and extracts progress deltas for active threads.\n"
        "- **Human-in-the-loop:** Detected deltas are queued in `meta/pending_review.json` — click **⚖️ Review Proposals** right after generating to accept or reject them into `threads_ledger.json`.\n"
        "- **Context Guide:** Automatically refreshes `meta/guide_context.md` if glossary, ledger, or recent transcripts changed.",
    ),
    "REVIEW": (
        "Review Queue (HITL Ledger Gate)",
        "- AI pipelines never overwrite `threads_ledger.json` directly.\n"
        "- **✅ Accept:** Writes the proposed status and history note into `meta/threads_ledger.json`.\n"
        "- **❌ Reject:** Discards the proposal.\n"
        "- **⏭️ Skip:** Moves this item to the back of the queue so you can review the next one.",
    ),
    "FIREFLIES": (
        "Fireflies Transcript & Quota Manager",
        "- **🔄 Sync Fireflies:** Fetches new recordings from Fireflies into `sources/fireflies/` and rescues any pending recordings that finished transcribing.\n"
        "- **🏷️ Classify Unclassified:** Unrecognized meetings default safely to `ec` tier until you triage them to `onr_dev`, `volunteer`, `ec`, or `exclude`.\n"
        "- **🧹 Prune Oldest:** Previews recordings that are SHA-256 verified on disk AND indexed in `library.json` before deleting them from Fireflies cloud quota.",
    ),
    "FIREFLIES_CLASSIFY": (
        "Fireflies Classification Triage",
        "- Assigns an audience tier override in `meta/fireflies_overrides.json` and immediately re-indexes `library.json`.\n"
        "- **ONR (`onr_dev`)** exposes the transcript to `/onm-context build tier:onr_dev`.\n"
        "- **Exclude** omits the recording from all summaries and bundles.",
    ),
    "MAINTENANCE": (
        "Maintenance & Power-User Overrides",
        "- **🧠 Rebuild Guide Now:** Manually regenerates `meta/guide_context.md` (an internal disambiguation prompt aid used when summarizing EC transcripts and digests; not placed inside XML bundles).\n"
        "- **🤖 Summarize All Stale:** Summarizes every stale or missing entry across all tiers/dates in `library.json`.\n"
        "- **🗑️ Flush Caches:** Deletes volatile files under `cache/` without touching `sources/` or `state/`.",
    ),
}


def _prune_expired_ui_sessions(max_age_days: int = 7) -> int:
    sessions_dir = Path(config.STATE_DIR) / "ui_sessions"
    if not sessions_dir.exists():
        return 0
    cutoff = time.time() - (max_age_days * 86400)
    pruned = 0
    for p in sessions_dir.glob("*.json"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                pruned += 1
        except OSError:
            pass
    return pruned


def _save_fireflies_override(rec_id: str, override: FirefliesOverride) -> None:
    meta_dir = Path(config.META_DIR)
    meta_dir.mkdir(parents=True, exist_ok=True)
    ov_path = meta_dir / "fireflies_overrides.json"
    raw = {}
    if ov_path.exists():
        try:
            raw = json.loads(ov_path.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
    raw[rec_id] = override.model_dump(exclude_none=True)
    ov_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")


def _get_unclassified_fireflies(lib: ContextLibrary, skipped_ids: list[str] | None = None):
    skipped = set(skipped_ids or [])
    return [
        e for e in lib.query(source_type="meeting_transcript")
        if e.tagged_by == "fireflies:auto_default_ec" and not e.excluded and e.id not in skipped
    ]


def load_queue() -> list[dict]:
    queue_path = Path(config.META_DIR) / "pending_review.json"
    if not queue_path.exists():
        return []
    try:
        raw = queue_path.read_text(encoding="utf-8").strip()
        return json.loads(raw) if raw else []
    except Exception:
        return []


def save_queue(queue: list[dict]):
    queue_path = Path(config.META_DIR) / "pending_review.json"
    if not queue:
        if queue_path.exists():
            queue_path.unlink()
    else:
        queue_path.write_text(json.dumps(queue, indent=2), encoding="utf-8")


def _format_sync_age(sync_state) -> str:
    fresh, age_min = is_sync_fresh_state(sync_state, max_age_minutes=SYNC_FRESHNESS_MINUTES)
    if age_min is None:
        return "Never recorded"
    if age_min < 1:
        age_txt = "just now"
    elif age_min < 60:
        age_txt = f"{age_min}m ago"
    elif age_min < 1440:
        age_txt = f"{age_min // 60}h ago"
    else:
        age_txt = f"{age_min // 1440}d ago"
    return f"{age_txt} ({'Fresh' if fresh else 'Stale'})"


def _consume_banner(session: MenuSession) -> str | None:
    banner = session.status_banner
    session.status_banner = None
    return banner


def _get_available_digest_months(lib: ContextLibrary, source_key: str) -> list[str]:
    months: set[str] = set()
    now_utc = datetime.now(timezone.utc)
    for offset in range(3):
        idx = (now_utc.year * 12 + (now_utc.month - 1)) - offset
        months.add(f"{idx // 12:04d}-{(idx % 12) + 1:02d}")

    if source_key in ("ec_transcript", "meeting_transcript"):
        for e in lib.query(source_type=source_key):
            if not e.excluded and len(e.date) >= 7:
                months.add(e.date[:7])
    elif source_key.startswith("discord:"):
        cat = source_key.split(":", 1)[1]
        for e in lib.query(source_type="discord_history", category_tags=[cat]):
            if not e.excluded and len(e.date) >= 7:
                months.add(e.date[:7])

    return sorted(months, reverse=True)[:3]


def _get_bundle_defaults(session: MenuSession) -> tuple[str, str, str, bool]:
    ctx = session.data_context
    profile = ctx.get("bundle_profile", "compact")
    if profile not in ("compact", "hybrid", "full"):
        profile = "compact"
    tier = ctx.get("bundle_tier", "ec")
    if tier not in ("ec", "onr_dev", "volunteer"):
        tier = "ec"
    since = ctx.get("bundle_since", "all")
    if since not in ("30d", "90d", "all"):
        since = "all"
    force_resync = bool(ctx.get("bundle_force_resync", False))
    return profile, tier, since, force_resync


async def handle_main_screen(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    session.current_screen = "MAIN"
    banner = _consume_banner(session)
    await session_store.put_async(session.session_id, session)

    lib = ContextLibrary()
    entries = lib.query()
    total_stale, _ = await asyncio.to_thread(count_stale_summaries, lib)
    guide_p = Path(config.META_DIR) / "guide_context.md"
    if guide_p.exists():
        guide_date = datetime.fromtimestamp(guide_p.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
        guide_stale = await asyncio.to_thread(is_guide_stale, lib)
        guide_label = f"Updated {guide_date}" + (" (Stale — auto-rebuilds)" if guide_stale else " (Fresh)")
    else:
        guide_label = "Missing (auto-builds on first run)"

    sync_state = await get_sync_status_async()
    queue = await asyncio.to_thread(load_queue)
    queue_count = len(queue)
    queue_label = f"⚖️ Review Queue ({queue_count})" if queue_count > 0 else "⚖️ Review Queue"

    pending_reg = await pending_store.get_async("pending_transcription")
    alert_state = await alert_store.get_async("alert_state")
    pending_count = len(pending_reg.items) if pending_reg else 0
    unclassified_count = len(_get_unclassified_fireflies(lib))
    last_mins = alert_state.last_quota_minutes if alert_state else 0.0

    ff_warn = (last_mins >= config.FIREFLIES_ALERT_MINUTES) or (pending_count > 0) or (unclassified_count > 0)
    if last_mins > 0:
        ff_btn_label = f"🎙️ Fireflies ({last_mins:.0f}/{config.FIREFLIES_QUOTA_MINUTES}m)"
    elif pending_count > 0:
        ff_btn_label = f"🎙️ Fireflies ({pending_count} pending)"
    else:
        ff_btn_label = "🎙️ Fireflies"

    content = (
        "🧠 **Scribe Workspace**\n\n"
        f"**Library:** `{len(entries)}` indexed sources | Last Full Sync: `{_format_sync_age(sync_state)}`\n"
        f"**Summaries:** `{total_stale}` stale/missing *(auto-prepared during Compact/Hybrid builds)*\n"
        f"**Context Guide:** `{guide_label}`\n"
        f"**Review Queue:** `{queue_count}` pending ledger proposal(s)\n"
        f"**Fireflies:** `{last_mins:.0f}/{config.FIREFLIES_QUOTA_MINUTES}m` | `{pending_count}` pending | `{unclassified_count}` unclassified"
    )
    content = append_status_banner(content, banner)

    spec = ScreenSpec(
        content=content,
        embed=None,
        attachments=[],
        clear_attachments=True,
        buttons=[
            ButtonSpec(label="📦 Build Bundle", action="nav_bundles", style=discord.ButtonStyle.primary, row=0),
            ButtonSpec(label="📜 Monthly Digests", action="nav_digests", style=discord.ButtonStyle.primary, row=0),
            ButtonSpec(
                label=queue_label,
                action="nav_review",
                style=discord.ButtonStyle.success if queue_count > 0 else discord.ButtonStyle.secondary,
                row=0,
            ),
            ButtonSpec(label="🔄 Sync Sources Now", action="sync_now", style=discord.ButtonStyle.secondary, row=1),
            ButtonSpec(
                label=ff_btn_label,
                action="nav_fireflies",
                style=discord.ButtonStyle.danger if ff_warn else discord.ButtonStyle.secondary,
                row=1,
            ),
            ButtonSpec(label="⚙️ Maintenance", action="nav_maintenance", style=discord.ButtonStyle.secondary, row=1),
            ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=2),
            ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=2),
        ],
    )
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_sync_now(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    steps = [
        "Sync recent Discord channel logs",
        "Sync Fireflies transcripts",
        "Sync GitHub snapshot docs & activity",
        "Index library.json",
    ]
    progress = WorkspaceProgress(interaction, session, steps, "Scribe  ›  Sync Sources")
    await progress.update(0, "🟦", force=True)

    async def _step_cb(idx: int, detail: str):
        if idx > 0:
            await progress.update(idx - 1, "🟩")
        await progress.update(idx, "🟦", detail=detail, force=True)

    state, _, full_log = await run_full_library_sync(
        bot_client=interaction.client,
        lookback_months=6,
        force=True,
        max_age_minutes=SYNC_FRESHNESS_MINUTES,
        progress_cb=_step_cb,
    )
    await progress.update(3, "🟩")

    prefix = "✅ **Full Sync Complete:**" if state.last_full_sync_at else "⚠️ **Sync Completed with Warnings:**"
    first_lines = " | ".join(line for line in full_log.splitlines()[:4] if line.strip())
    session.status_banner = f"{prefix} {state.last_sync_summary or first_lines}"
    await handle_main_screen(interaction, session)


async def handle_nav_bundles(
    interaction: discord.Interaction,
    session: MenuSession,
    payload: str = None,
    attachments: list | None = None,
):
    session.current_screen = "BUNDLES"
    banner = _consume_banner(session)
    profile, tier, since_choice, force_resync = _get_bundle_defaults(session)
    await session_store.put_async(session.session_id, session)

    lib = ContextLibrary()
    sync_state = await get_sync_status_async()
    sync_fresh, sync_age = is_sync_fresh_state(sync_state, max_age_minutes=SYNC_FRESHNESS_MINUTES)

    since_param = None if since_choice == "all" else since_choice
    since_dt = parse_since_utc(since_param) if since_param else None
    since_date_str = since_dt.strftime("%Y-%m-%d") if since_dt else None
    older_than = 30 if profile == "hybrid" else None

    if profile == "full":
        prep_line = "None needed (`Full` bundle uses raw logs directly)"
    else:
        total_stale, llm_stale = await asyncio.to_thread(
            count_stale_summaries,
            lib,
            max_tier=tier,
            since=since_date_str,
            older_than_days=older_than,
        )
        guide_note = ""
        if tier == "ec":
            g_stale = await asyncio.to_thread(is_guide_stale, lib)
            guide_note = " + rebuild guide" if g_stale else " + guide fresh"
        prep_line = f"`{total_stale}` stale entry(s) (`{llm_stale}` LLM call(s){guide_note})"

    if force_resync:
        sync_plan = "Will force re-sync all sources"
    elif sync_fresh:
        sync_plan = f"Fresh (`{sync_age}m` ago — auto-skipped)"
    else:
        sync_plan = f"`{_format_sync_age(sync_state)}` — will auto-sync"

    has_bundle_artifact = bool(
        session.last_artifact_path
        and Path(session.last_artifact_path).exists()
        and Path(session.last_artifact_path).name.startswith("onm_context_")
    )

    content = (
        "🧠 **Scribe  ›  Build Context Bundle**\n\n"
        f"**Profile:** `{profile}` | **Tier:** `{tier}` | **Window:** `{since_choice}`\n"
        f"**Source Sync:** {sync_plan}\n"
        f"**Auto-Prepare:** {prep_line}"
    )
    content = append_status_banner(content, banner)

    sync_btn_label = "Sync: Force Re-Sync" if force_resync else "Sync: Auto (20m)"
    buttons = [
        ButtonSpec(label="◀ Home", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔄 Refresh", action="nav_bundles", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
        ButtonSpec(
            label="Compact",
            action="bundle_set_profile",
            payload="compact",
            style=discord.ButtonStyle.primary if profile == "compact" else discord.ButtonStyle.secondary,
            row=1,
        ),
        ButtonSpec(
            label="Hybrid",
            action="bundle_set_profile",
            payload="hybrid",
            style=discord.ButtonStyle.primary if profile == "hybrid" else discord.ButtonStyle.secondary,
            row=1,
        ),
        ButtonSpec(
            label="Full",
            action="bundle_set_profile",
            payload="full",
            style=discord.ButtonStyle.primary if profile == "full" else discord.ButtonStyle.secondary,
            row=1,
        ),
        ButtonSpec(
            label=sync_btn_label,
            action="bundle_toggle_resync",
            style=discord.ButtonStyle.danger if force_resync else discord.ButtonStyle.secondary,
            row=1,
        ),
        ButtonSpec(
            label="Tier: EC",
            action="bundle_set_tier",
            payload="ec",
            style=discord.ButtonStyle.primary if tier == "ec" else discord.ButtonStyle.secondary,
            row=2,
        ),
        ButtonSpec(
            label="Tier: ONR Dev",
            action="bundle_set_tier",
            payload="onr_dev",
            style=discord.ButtonStyle.primary if tier == "onr_dev" else discord.ButtonStyle.secondary,
            row=2,
        ),
        ButtonSpec(
            label="Tier: Volunteer",
            action="bundle_set_tier",
            payload="volunteer",
            style=discord.ButtonStyle.primary if tier == "volunteer" else discord.ButtonStyle.secondary,
            row=2,
        ),
        ButtonSpec(
            label="Window: 30d",
            action="bundle_set_since",
            payload="30d",
            style=discord.ButtonStyle.primary if since_choice == "30d" else discord.ButtonStyle.secondary,
            row=3,
        ),
        ButtonSpec(
            label="Window: 90d",
            action="bundle_set_since",
            payload="90d",
            style=discord.ButtonStyle.primary if since_choice == "90d" else discord.ButtonStyle.secondary,
            row=3,
        ),
        ButtonSpec(
            label="Window: All Time",
            action="bundle_set_since",
            payload="all",
            style=discord.ButtonStyle.primary if since_choice == "all" else discord.ButtonStyle.secondary,
            row=3,
        ),
        ButtonSpec(label="🚀 Generate Bundle", action="bundle_build", style=discord.ButtonStyle.success, row=4),
    ]
    if has_bundle_artifact:
        buttons.append(
            ButtonSpec(label="📩 Also DM Me", action="dm_artifact", style=discord.ButtonStyle.secondary, row=4)
        )

    spec = ScreenSpec(
        content=content,
        embed=None,
        attachments=attachments or [],
        clear_attachments=True,
        buttons=buttons,
    )
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_bundle_set_profile(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if payload in ("compact", "hybrid", "full"):
        session.data_context["bundle_profile"] = payload
    await handle_nav_bundles(interaction, session)


async def handle_bundle_set_tier(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if payload in ("ec", "onr_dev", "volunteer"):
        session.data_context["bundle_tier"] = payload
    await handle_nav_bundles(interaction, session)


async def handle_bundle_set_since(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if payload in ("30d", "90d", "all"):
        session.data_context["bundle_since"] = payload
    await handle_nav_bundles(interaction, session)


async def handle_bundle_toggle_resync(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    session.data_context["bundle_force_resync"] = not bool(session.data_context.get("bundle_force_resync", False))
    await handle_nav_bundles(interaction, session)


async def handle_bundle_build(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    profile, tier, since_choice, force_resync = _get_bundle_defaults(session)
    since_param = None if since_choice == "all" else since_choice
    since_dt = parse_since_utc(since_param) if since_param else None
    since_date_str = since_dt.strftime("%Y-%m-%d") if since_dt else None
    older_than = 30 if profile == "hybrid" else None

    needs_prep = profile in ("compact", "hybrid")
    steps = ["Sync Sources" if force_resync else "Check & Sync Sources"]
    if needs_prep:
        steps.append("Auto-Prepare Guide & Scoped Summaries")
    steps.append("Compile Context Bundle XML")
    compile_step_idx = len(steps) - 1

    progress = WorkspaceProgress(interaction, session, steps, f"Building {profile.title()} Bundle ({tier})")
    await progress.update(0, "🟦", detail="Checking freshness", force=True)

    try:
        async def _sync_cb(_idx: int, detail: str):
            await progress.update(0, "🟦", detail=detail)

        _, skipped_sync, _ = await run_full_library_sync(
            bot_client=interaction.client,
            lookback_months=6,
            force=force_resync,
            max_age_minutes=SYNC_FRESHNESS_MINUTES,
            progress_cb=_sync_cb,
        )
        await progress.update(0, "🟩")

        summarized_count = 0
        guide_rebuilt = False
        if needs_prep:
            await progress.update(1, "🟦", detail="Scanning scoped entries", force=True)
            lib = ContextLibrary()
            async with library_sync_lock:
                if tier == "ec":
                    await progress.update(1, "🟦", detail="Checking guide_context.md")
                    _, guide_rebuilt = await ensure_guide_fresh(lib)
                total_stale, _ = await asyncio.to_thread(
                    count_stale_summaries,
                    lib,
                    max_tier=tier,
                    since=since_date_str,
                    older_than_days=older_than,
                )
                if total_stale > 0:
                    async def _sum_cb(idx: int, total: int, title: str):
                        await progress.update(1, "🟦", detail=f"Summarizing {idx}/{total}: {title[:24]}")

                    summarized_count = await summarize_stale_transcripts(
                        lib,
                        force=False,
                        max_tier=tier,
                        since=since_date_str,
                        older_than_days=older_than,
                        progress_cb=_sum_cb,
                    )
            await progress.update(1, "🟩")

        await progress.update(compile_step_idx, "🟦", detail="Assembling XML", force=True)
        req = ContextBuildRequest(profile=profile, since=since_param, max_tier=tier)
        bundle_str, filepath, size_bytes = await build_bundle(
            args=req,
            caller_name=f"@{interaction.user.name}",
            lib=ContextLibrary(),
        )
        await progress.update(compile_step_idx, "🟩")

        session.data_context["bundle_force_resync"] = False
        session.last_artifact_path = filepath
        session.last_artifact_name = Path(filepath).name

        file_obj, attached_name, was_gz, attach_err = await prepare_workspace_attachment(filepath)
        size_kb = size_bytes / 1024
        est_tokens = len(bundle_str) // 4
        notes = []
        notes.append("sync skipped (fresh)" if skipped_sync else "sources synced")
        if guide_rebuilt:
            notes.append("guide rebuilt")
        if summarized_count:
            notes.append(f"{summarized_count} summary(ies) generated")
        if was_gz:
            notes.append(f"attached as `{attached_name}` (gzip)")

        banner = (
            f"✅ **Bundle Built:** `{Path(filepath).name}` ({size_kb:.1f} KB, ~{est_tokens:,} tokens)\n"
            f"Pipeline: {', '.join(notes)}\n"
            f"Host path: `{filepath}`"
        )
        if attach_err:
            banner += f"\n⚠️ {attach_err}"

        session.status_banner = banner

        if progress.token_expired:
            await dm_workspace_artifact(interaction, session)
            await session_store.put_async(session.session_id, session)
            return

        attachments = [file_obj] if file_obj else []
        await handle_nav_bundles(interaction, session, attachments=attachments)
    except Exception as e:
        logger.exception(f"Bundle build failed: {e}")
        session.status_banner = f"❌ **Bundle build failed:** {e}"
        if not progress.token_expired:
            await handle_nav_bundles(interaction, session)


async def handle_nav_digests(
    interaction: discord.Interaction,
    session: MenuSession,
    payload: str = None,
    attachments: list | None = None,
):
    session.current_screen = "DIGESTS"
    banner = _consume_banner(session)

    lib = ContextLibrary()
    source_key = session.data_context.get("digest_source", "ec_transcript")
    if source_key not in ("ec_transcript", "meeting_transcript", "discord:leadership"):
        source_key = "ec_transcript"
    months = _get_available_digest_months(lib, source_key)
    selected_month = session.data_context.get("digest_month")
    if selected_month not in months:
        selected_month = months[0]
    session.data_context["digest_source"] = source_key
    session.data_context["digest_month"] = selected_month
    await session_store.put_async(session.session_id, session)

    digest_filename = f"{source_key.replace(':', '_')}_{selected_month}.md"
    existing_digest = Path(config.DIGESTS_DIR) / digest_filename
    if existing_digest.exists():
        mtime_str = datetime.fromtimestamp(existing_digest.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        existing_label = f"`{digest_filename}` (last generated {mtime_str})"
    else:
        existing_label = "*Not generated yet for this month*"

    queue_count = len(await asyncio.to_thread(load_queue))
    has_digest_artifact = bool(
        session.last_artifact_path
        and Path(session.last_artifact_path).exists()
        and Path(session.last_artifact_path).parent.resolve() == Path(config.DIGESTS_DIR).resolve()
    )

    source_names = {
        "ec_transcript": "EC Meetings (+ 30d GitHub Activity)",
        "meeting_transcript": "All Meeting Transcripts",
        "discord:leadership": "Discord #leadership",
    }

    content = (
        "🧠 **Scribe  ›  Monthly Digests & Ledger Proposals**\n"
        "*Creates an executive `.md` brief and queues proposed `threads_ledger.json` updates in Review Queue.*\n\n"
        f"**Selected Source:** `{source_names[source_key]}`\n"
        f"**Target Month:** `{selected_month}`\n"
        f"**Existing Digest:** {existing_label}\n"
        f"**Pending Review Proposals:** `{queue_count}`"
    )
    content = append_status_banner(content, banner)

    buttons = [
        ButtonSpec(label="◀ Home", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔄 Refresh", action="nav_digests", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
        ButtonSpec(
            label="EC Meetings",
            action="digest_set_source",
            payload="ec_transcript",
            style=discord.ButtonStyle.primary if source_key == "ec_transcript" else discord.ButtonStyle.secondary,
            row=1,
        ),
        ButtonSpec(
            label="All Meetings",
            action="digest_set_source",
            payload="meeting_transcript",
            style=discord.ButtonStyle.primary if source_key == "meeting_transcript" else discord.ButtonStyle.secondary,
            row=1,
        ),
        ButtonSpec(
            label="#leadership",
            action="digest_set_source",
            payload="discord:leadership",
            style=discord.ButtonStyle.primary if source_key == "discord:leadership" else discord.ButtonStyle.secondary,
            row=1,
        ),
    ]
    for m in months:
        buttons.append(
            ButtonSpec(
                label=m,
                action="digest_set_month",
                payload=m,
                style=discord.ButtonStyle.primary if m == selected_month else discord.ButtonStyle.secondary,
                row=2,
            )
        )

    buttons.append(
        ButtonSpec(label="✨ Generate Digest", action="digest_run", style=discord.ButtonStyle.success, row=3)
    )
    if queue_count > 0:
        buttons.append(
            ButtonSpec(
                label=f"⚖️ Review Proposals ({queue_count})",
                action="nav_review",
                style=discord.ButtonStyle.primary,
                row=3,
            )
        )
    if has_digest_artifact:
        buttons.append(
            ButtonSpec(label="📩 Also DM Me", action="dm_artifact", style=discord.ButtonStyle.secondary, row=3)
        )

    spec = ScreenSpec(
        content=content,
        embed=None,
        attachments=attachments or [],
        clear_attachments=True,
        buttons=buttons,
    )
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_digest_set_source(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if payload in ("ec_transcript", "meeting_transcript", "discord:leadership"):
        session.data_context["digest_source"] = payload
    await handle_nav_digests(interaction, session)


async def handle_digest_set_month(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if payload:
        session.data_context["digest_month"] = payload
    await handle_nav_digests(interaction, session)


async def handle_digest_run(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    source_key = session.data_context.get("digest_source", "ec_transcript")
    lib = ContextLibrary()
    months = _get_available_digest_months(lib, source_key)
    target_month = session.data_context.get("digest_month") or months[0]

    steps = [
        "Check & Sync Sources (20m window)",
        f"Ensure Guide Fresh & Generate {target_month} Digest",
    ]
    progress = WorkspaceProgress(interaction, session, steps, "Scribe  ›  Monthly Digest")
    await progress.update(0, "🟦", detail="Checking freshness", force=True)

    try:
        async def _sync_cb(_idx: int, detail: str):
            await progress.update(0, "🟦", detail=detail)

        await run_full_library_sync(
            bot_client=interaction.client,
            lookback_months=6,
            force=False,
            max_age_minutes=SYNC_FRESHNESS_MINUTES,
            progress_cb=_sync_cb,
        )
        await progress.update(0, "🟩")
        await progress.update(1, "🟦", detail="Checking guide_context.md", force=True)

        async with library_sync_lock:
            lib = ContextLibrary()
            await ensure_guide_fresh(lib)
            await progress.update(1, "🟦", detail=f"Summarizing {source_key} ({target_month})")
            digest_path, proposed_count = await run_monthly_digest(source_key, target_month, lib)

        await progress.update(1, "🟩")

        if not digest_path:
            session.status_banner = f"ℹ️ No entries found for `{source_key}` in `{target_month}`. Try selecting an earlier month."
            if not progress.token_expired:
                await handle_nav_digests(interaction, session)
            return

        session.last_artifact_path = str(digest_path)
        session.last_artifact_name = digest_path.name
        file_obj, _, _, attach_err = await prepare_workspace_attachment(digest_path)

        raw_md = await asyncio.to_thread(digest_path.read_text, encoding="utf-8")
        body_md = raw_md.split("---\n\n", 1)[-1].strip()
        preview = body_md[:380].rstrip() + ("…" if len(body_md) > 380 else "")

        banner = (
            f"✅ **Digest Generated:** `{digest_path.name}` | Queued **{proposed_count}** ledger proposal(s) in Review Queue.\n"
            f"```markdown\n{preview}\n```"
        )
        if attach_err:
            banner += f"\n⚠️ {attach_err}"
        session.status_banner = banner

        if progress.token_expired:
            await dm_workspace_artifact(interaction, session)
            await session_store.put_async(session.session_id, session)
            return

        attachments = [file_obj] if file_obj else []
        await handle_nav_digests(interaction, session, attachments=attachments)
    except Exception as e:
        logger.exception(f"Monthly digest failed: {e}")
        session.status_banner = f"❌ **Monthly digest failed:** {e}"
        if not progress.token_expired:
            await handle_nav_digests(interaction, session)


async def handle_nav_review(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    session.current_screen = "REVIEW"
    banner = _consume_banner(session)
    await session_store.put_async(session.session_id, session)

    queue = await asyncio.to_thread(load_queue)
    if not queue:
        content = (
            "🧠 **Scribe  ›  Review Queue**\n\n"
            "🎉 *No pending AI ledger updates to review! You are all caught up.*"
        )
        content = append_status_banner(content, banner)
        buttons = [
            ButtonSpec(label="◀ Home", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="🔄 Refresh", action="nav_review", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
            ButtonSpec(label="📜 Go to Monthly Digests", action="nav_digests", style=discord.ButtonStyle.primary, row=1),
        ]
    else:
        item = queue[0]
        content = (
            "🧠 **Scribe  ›  Review Queue**\n"
            f"*Proposal 1 of {len(queue)}*\n\n"
            f"**Thread ID:** `{item.get('thread_id')}`\n"
            f"**Proposed Status:** `{item.get('status')}`\n"
            f"**Update Date:** `{item.get('date')}` | **Source Run:** `{item.get('source_run')}`\n"
            f"**History Note:**\n> {item.get('history_note')}"
        )
        content = append_status_banner(content, banner)
        buttons = [
            ButtonSpec(label="◀ Home", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="🔄 Refresh", action="nav_review", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
            ButtonSpec(label="✅ Accept", action="review_action", payload="accept", style=discord.ButtonStyle.success, row=1),
            ButtonSpec(label="❌ Reject", action="review_action", payload="reject", style=discord.ButtonStyle.danger, row=1),
            ButtonSpec(label="⏭️ Skip", action="review_action", payload="skip", style=discord.ButtonStyle.secondary, row=1),
        ]

    spec = ScreenSpec(content=content, embed=None, attachments=[], clear_attachments=True, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_review_action(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    def _apply_review() -> str:
        queue = load_queue()
        if not queue:
            return "ℹ️ Queue is already empty."
        item = queue.pop(0)
        tid = item.get("thread_id")
        if payload == "skip":
            queue.append(item)
            save_queue(queue)
            return f"⏭️ Skipped proposal for `{tid}`."
        if payload == "reject":
            save_queue(queue)
            return f"❌ Rejected proposal for `{tid}`."
        if payload == "accept":
            ledger_path = Path(config.META_DIR) / "threads_ledger.json"
            ledger = load_threads_ledger(ledger_path)

            if tid not in ledger:
                ledger[tid] = ThreadEntry(
                    title=f"New Thread: {tid}",
                    category="other",
                    status=item.get("status", "active"),
                    summary="AI proposed thread. Needs human summary.",
                    last_updated=item.get("date", ""),
                    last_updated_by_run=item.get("source_run", ""),
                )
            entry = ledger[tid]
            if item.get("status"):
                entry.status = item.get("status")
            if item.get("date"):
                entry.last_updated = item.get("date")
            if item.get("source_run"):
                entry.last_updated_by_run = item.get("source_run")

            entry.history.append(
                ThreadHistoryNote(
                    date=item.get("date"),
                    note=item.get("history_note"),
                    source_entry=item.get("source_run"),
                )
            )
            ledger_path.write_text(
                json.dumps({k: v.model_dump(exclude_none=True) for k, v in ledger.items()}, indent=2),
                encoding="utf-8",
            )
            save_queue(queue)
            return f"✅ Accepted `{tid}` into `threads_ledger.json`."
        return ""

    session.status_banner = await asyncio.to_thread(_apply_review)
    await handle_nav_review(interaction, session)


async def handle_nav_fireflies(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    await defer_workspace(interaction)
    session.current_screen = "FIREFLIES"
    banner = _consume_banner(session)
    await session_store.put_async(session.session_id, session)

    quota = None
    quota_err = None
    if config.FIREFLIES_API_KEY:
        try:
            quota = await fetch_quota()
            alert_state = await alert_store.get_async("alert_state") or FirefliesAlertState()
            alert_state.last_quota_minutes = quota.minutes_consumed
            await alert_store.put_async("alert_state", alert_state)
        except Exception as e:
            quota_err = str(e)
    else:
        quota_err = "FIREFLIES_API_KEY is not set in secrets/.env."

    raw_dir = Path(config.FIREFLIES_RAW_DIR)
    verified_count = len(list(raw_dir.glob("*.json"))) if raw_dir.exists() else 0

    pending_reg = await pending_store.get_async("pending_transcription") or FirefliesPendingRegistry()
    pending_items = sorted(pending_reg.items.values(), key=lambda x: x.date, reverse=True)

    lib = ContextLibrary()
    unclassified = _get_unclassified_fireflies(lib)

    content = "🧠 **Scribe  ›  Fireflies Transcript & Quota Manager**\n\n"
    if quota:
        pct = (quota.minutes_consumed / max(1, config.FIREFLIES_QUOTA_MINUTES)) * 100
        warn = " ⚠️ *Near limit!*" if quota.minutes_consumed >= config.FIREFLIES_ALERT_MINUTES else ""
        content += f"**Cloud Quota:** `{quota.minutes_consumed:.1f} / {config.FIREFLIES_QUOTA_MINUTES} min` ({pct:.0f}%){warn}\n"
        content += f"**Remote Transcripts:** `{quota.num_transcripts}`\n"
    elif quota_err:
        content += f"**Cloud Quota:** *Unavailable ({quota_err})*\n"

    content += f"**Verified Local Archives:** `{verified_count}`\n"
    content += f"**Pending Transcription (Skipped/Empty):** `{len(pending_items)}`\n"
    content += f"**Unclassified (Defaulted to EC):** `{len(unclassified)}`\n"

    if pending_items:
        content += "\n**⏳ Needs Manual Transcription on Fireflies:**\n"
        for item in pending_items[:5]:
            link = f" [Open](<{item.transcript_url}>)" if item.transcript_url else ""
            content += f"- `{item.date}` **{item.title}** (`{item.summary_status or 'pending'}`){link}\n"
        if len(pending_items) > 5:
            content += f"*(+{len(pending_items) - 5} more pending)*\n"

    if unclassified:
        content += "\n**🔒 Defaulted to EC (Review if ONR/Volunteer):**\n"
        for entry in unclassified[:5]:
            content += f"- `{entry.date}` {entry.title} (`{entry.external_id or entry.id}`)\n"

    content = append_status_banner(content, banner)

    api_disabled = not bool(config.FIREFLIES_API_KEY)
    buttons = [
        ButtonSpec(label="◀ Home", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔄 Sync Fireflies", action="ff_sync", style=discord.ButtonStyle.primary, row=0, disabled=api_disabled),
        ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
        ButtonSpec(label="🧹 Prune Oldest 5", action="ff_prune_preview", payload="5", style=discord.ButtonStyle.danger, row=1, disabled=api_disabled),
        ButtonSpec(label="🧹 Prune Oldest 10", action="ff_prune_preview", payload="10", style=discord.ButtonStyle.danger, row=1, disabled=api_disabled),
    ]
    if unclassified:
        buttons.append(
            ButtonSpec(
                label=f"🏷️ Classify Unclassified ({len(unclassified)})",
                action="nav_ff_classify",
                style=discord.ButtonStyle.success,
                row=2,
            )
        )
    spec = ScreenSpec(content=content, embed=None, attachments=[], clear_attachments=True, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_nav_ff_classify(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    session.current_screen = "FIREFLIES_CLASSIFY"
    banner = _consume_banner(session)
    lib = ContextLibrary()
    skipped = session.data_context.get("ff_skipped", [])
    unclassified = _get_unclassified_fireflies(lib, skipped)

    if not unclassified:
        session.data_context.pop("ff_skipped", None)
        await session_store.put_async(session.session_id, session)
        content = append_status_banner(
            "🧠 **Scribe  ›  Fireflies Classification Triage**\n\n🎉 *No unclassified Fireflies transcripts remaining!*",
            banner,
        )
        spec = ScreenSpec(
            content=content,
            embed=None,
            attachments=[],
            clear_attachments=True,
            buttons=[
                ButtonSpec(label="◀ Back", action="nav_fireflies", style=discord.ButtonStyle.secondary, row=0),
                ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
                ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
            ],
        )
        return await update_menu_message(interaction, spec, render_screen(session, spec))

    entry = unclassified[0]
    rec_id = entry.external_id or entry.id.replace("fireflies:", "")
    session.data_context["ff_classify_id"] = entry.id
    session.data_context["ff_classify_rec_id"] = rec_id
    await session_store.put_async(session.session_id, session)

    excerpt = ""
    if entry.source_path and Path(entry.source_path).exists():
        raw_text = await asyncio.to_thread(Path(entry.source_path).read_text, encoding="utf-8", errors="ignore")
        excerpt = raw_text[:450].strip()

    content = (
        f"🧠 **Scribe  ›  Fireflies Classification** ({len(unclassified)} remaining)\n\n"
        f"**Title:** {entry.title}\n"
        f"**Date:** `{entry.date}` | **ID:** `{rec_id}`"
    )
    if excerpt:
        content += f"\n\n**Preview:**\n```text\n{excerpt}\n```"
    content = append_status_banner(content, banner)

    buttons = [
        ButtonSpec(label="◀ Back", action="nav_fireflies", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="⏭️ Skip", action="ff_classify_skip", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
        ButtonSpec(label="🧪 ONR (onr_dev)", action="ff_set_tier", payload="onr_dev", style=discord.ButtonStyle.primary, row=1),
        ButtonSpec(label="🤝 Volunteer", action="ff_set_tier", payload="volunteer", style=discord.ButtonStyle.success, row=1),
        ButtonSpec(label="🔒 Confirm EC", action="ff_set_tier", payload="ec", style=discord.ButtonStyle.secondary, row=1),
        ButtonSpec(label="🚫 Exclude", action="ff_set_tier", payload="exclude", style=discord.ButtonStyle.danger, row=1),
    ]
    spec = ScreenSpec(content=content, embed=None, attachments=[], clear_attachments=True, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_ff_classify_skip(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    entry_id = session.data_context.get("ff_classify_id")
    if entry_id:
        skipped = session.data_context.setdefault("ff_skipped", [])
        if entry_id not in skipped:
            skipped.append(entry_id)
    await handle_nav_ff_classify(interaction, session)


async def handle_ff_set_tier(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    entry_id = session.data_context.get("ff_classify_id")
    rec_id = session.data_context.get("ff_classify_rec_id")
    if not entry_id or not rec_id or not payload:
        return await handle_nav_ff_classify(interaction, session)

    override_map = {
        "onr_dev": FirefliesOverride(source_type="meeting_transcript", category_tag="onr-meeting", audience_tier="onr_dev"),
        "volunteer": FirefliesOverride(source_type="meeting_transcript", category_tag="volunteer-meeting", audience_tier="volunteer"),
        "ec": FirefliesOverride(source_type="ec_transcript", category_tag="ec-meeting", audience_tier="ec"),
        "exclude": FirefliesOverride(excluded=True),
    }
    ov = override_map.get(payload)
    if ov:
        async with library_sync_lock:
            await asyncio.to_thread(_save_fireflies_override, rec_id, ov)
            await asyncio.to_thread(sync_all_sources)
        session.status_banner = f"✅ Classified `{rec_id}` as `{payload}`."

    await handle_nav_ff_classify(interaction, session)


async def handle_ff_sync(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    steps = ["Fetch transcripts from Fireflies API", "Re-index library.json"]
    progress = WorkspaceProgress(interaction, session, steps, "Scribe  ›  Sync Fireflies")
    await progress.update(0, "🟦", force=True)

    try:
        async with library_sync_lock:
            res = await sync_fireflies()
            await progress.update(0, "🟩")
            await progress.update(1, "🟦", force=True)
            updated, _, _ = await asyncio.to_thread(sync_all_sources)
            await record_fireflies_sync_async(
                newly_archived=res.newly_archived,
                rescued=res.rescued_from_pending,
                pending_count=len(res.pending_untranscribed),
            )
        await progress.update(1, "🟩")
        q_str = f"{res.quota.minutes_consumed:.1f}/{config.FIREFLIES_QUOTA_MINUTES}m" if res.quota else "n/a"
        session.status_banner = (
            f"✅ Fireflies synced | Quota: `{q_str}` | +{res.newly_archived} archived, "
            f"{res.rescued_from_pending} rescued, {len(res.pending_untranscribed)} pending | Library updated: `{updated}`"
        )
    except Exception as e:
        session.status_banner = f"❌ Fireflies sync failed: {e}"

    await handle_nav_fireflies(interaction, session)


async def handle_ff_prune_preview(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    await defer_workspace(interaction)
    limit = int(payload) if payload and payload.isdigit() else 5
    try:
        candidates = await list_prune_candidates(lib=ContextLibrary(), limit=limit)
    except Exception as e:
        session.status_banner = f"❌ Failed to fetch prune candidates: {e}"
        return await handle_nav_fireflies(interaction, session)

    if not candidates:
        session.status_banner = "ℹ️ No verified & indexed Fireflies recordings found to prune."
        return await handle_nav_fireflies(interaction, session)

    session.data_context["ff_prune_ids"] = [c.recording_id for c in candidates]
    session.current_screen = "FIREFLIES_PRUNE"
    await session_store.put_async(session.session_id, session)

    total_mins = sum(c.duration_minutes for c in candidates)
    content = (
        f"🧹 **Confirm Fireflies Prune ({len(candidates)} recordings, ~{total_mins:.1f} min)**\n\n"
        "Every item below is **SHA-256 verified** in `sources/fireflies/` and indexed in `library.json` "
        "with meaningful spoken content.\n\n"
    )
    for c in candidates:
        content += f"- `{c.date}` | `{c.duration_minutes:.1f}m` | `[{c.audience_tier}]` **{c.title}**\n"

    buttons = [
        ButtonSpec(label="◀ Cancel", action="nav_fireflies", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="✅ Confirm Delete from Fireflies", action="ff_prune_exec", style=discord.ButtonStyle.danger, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.secondary, row=0),
    ]
    spec = ScreenSpec(content=content, embed=None, attachments=[], clear_attachments=True, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_ff_prune_exec(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    ids = session.data_context.pop("ff_prune_ids", [])
    await session_store.put_async(session.session_id, session)
    if not ids:
        session.status_banner = "ℹ️ No prune candidates queued."
        return await handle_nav_fireflies(interaction, session)

    progress = WorkspaceProgress(
        interaction,
        session,
        [f"Delete {len(ids)} verified recording(s) from Fireflies"],
        "Scribe  ›  Prune Fireflies",
    )
    await progress.update(0, "🟦", detail="Pacing deletes for API rate limits", force=True)

    try:
        prune_res = await prune_recordings(ids, lib=ContextLibrary())
        await progress.update(0, "🟩")
        session.status_banner = (
            f"🧹 Pruned `{len(prune_res.deleted_ids)}` recording(s) (~{prune_res.freed_minutes:.1f}m freed) | "
            f"Skipped: {len(prune_res.skipped)} | Failed: {len(prune_res.failed)}"
        )
    except Exception as e:
        session.status_banner = f"❌ Prune failed: {e}"

    await handle_nav_fireflies(interaction, session)


async def handle_nav_maintenance(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    session.current_screen = "MAINTENANCE"
    banner = _consume_banner(session)
    await session_store.put_async(session.session_id, session)

    lib = ContextLibrary()
    total_stale, llm_stale = await asyncio.to_thread(count_stale_summaries, lib)
    sync_state = await get_sync_status_async()
    guide_p = Path(config.META_DIR) / "guide_context.md"
    if guide_p.exists():
        g_date = datetime.fromtimestamp(guide_p.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        g_state = "Stale" if await asyncio.to_thread(is_guide_stale, lib) else "Fresh"
        guide_info = f"`{g_date}` ({g_state})"
    else:
        guide_info = "`Missing`"

    unmapped = await asyncio.to_thread(get_unmapped_entities)
    top_unmapped = sorted(unmapped.items(), key=lambda kv: kv[1].get("count", 0), reverse=True)[:5]

    content = (
        "🧠 **Scribe  ›  Maintenance & Power-User Overrides**\n\n"
        f"**Last Full Sync:** `{_format_sync_age(sync_state)}`"
        + (f" — {sync_state.last_sync_summary}" if sync_state.last_sync_summary else "")
        + f"\n**Context Guide (`guide_context.md`):** {guide_info}\n"
        f"**Global Stale Summaries:** `{total_stale}` ({llm_stale} LLM calls)\n"
        f"**Unmapped Entity Aliases:** `{len(unmapped)}`\n"
    )
    if top_unmapped:
        sample = ", ".join(f"`{name}`" for name, _ in top_unmapped)
        content += f"*(Top unmapped: {sample})*\n"

    content = append_status_banner(content, banner)

    buttons = [
        ButtonSpec(label="◀ Home", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔄 Refresh", action="nav_maintenance", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
        ButtonSpec(label="🧠 Rebuild Guide Now", action="maint_rebuild_guide", style=discord.ButtonStyle.primary, row=1),
        ButtonSpec(
            label=f"🤖 Summarize All Stale ({total_stale})",
            action="maint_summarize_all",
            style=discord.ButtonStyle.primary,
            row=1,
            disabled=(total_stale == 0),
        ),
        ButtonSpec(label="🗑️ Flush Caches", action="maint_flush_caches", style=discord.ButtonStyle.danger, row=1),
    ]
    spec = ScreenSpec(content=content, embed=None, attachments=[], clear_attachments=True, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_maint_rebuild_guide(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    steps = ["Load Glossary, Ledger & Recent Transcripts", "Rebuild meta/guide_context.md"]
    progress = WorkspaceProgress(interaction, session, steps, "Scribe  ›  Rebuild Context Guide")
    await progress.update(0, "🟩")
    await progress.update(1, "🟦", detail="Calling LLM", force=True)

    try:
        path = await build_guide_context(ContextLibrary())
        await progress.update(1, "🟩")
        session.status_banner = f"✅ Rebuilt `{path.name}` at `{path}`."
    except Exception as e:
        session.status_banner = f"❌ Guide rebuild failed: {e}"

    if not progress.token_expired:
        await handle_nav_maintenance(interaction, session)


async def handle_maint_summarize_all(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    steps = ["Scan entire library for stale entries", "Run LLM summarization pipeline"]
    progress = WorkspaceProgress(interaction, session, steps, "Scribe  ›  Summarize All Stale")
    await progress.update(0, "🟩")
    await progress.update(1, "🟦", force=True)

    try:
        lib = ContextLibrary()

        async def _sum_cb(idx: int, total: int, title: str):
            await progress.update(1, "🟦", detail=f"{idx}/{total}: {title[:26]}")

        async with library_sync_lock:
            count = await summarize_stale_transcripts(lib, force=False, progress_cb=_sum_cb)
        await progress.update(1, "🟩")
        session.status_banner = f"✅ Summarized `{count}` stale/missing document(s)."
    except Exception as e:
        session.status_banner = f"❌ Summarization stopped: {e}"

    if not progress.token_expired:
        await handle_nav_maintenance(interaction, session)


async def handle_maint_flush_caches(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    def _clear() -> int:
        cache_dir = Path(config.CACHE_DIR)
        deleted = 0
        if cache_dir.exists():
            for root, _, files in os.walk(cache_dir):
                for file in files:
                    os.remove(os.path.join(root, file))
                    deleted += 1
        return deleted

    deleted_files = await asyncio.to_thread(_clear)
    session.status_banner = f"🗑️ Flushed `{deleted_files}` cached pipeline file(s)."
    await handle_nav_maintenance(interaction, session)


async def handle_dm_artifact(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    _, msg = await dm_workspace_artifact(interaction, session)
    session.status_banner = msg
    target = session.current_screen if session.current_screen in ("BUNDLES", "DIGESTS") else "MAIN"
    if target == "BUNDLES":
        await handle_nav_bundles(interaction, session)
    elif target == "DIGESTS":
        await handle_nav_digests(interaction, session)
    else:
        await handle_main_screen(interaction, session)


async def handle_guide_show(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    screen_key = session.current_screen if session.current_screen in SCRIBE_GUIDES else "MAIN"
    title, body = SCRIBE_GUIDES[screen_key]
    await render_guide_screen(interaction, session, title, body)


SCREEN_HANDLERS = {
    "MAIN": handle_main_screen,
    "BUNDLES": handle_nav_bundles,
    "DIGESTS": handle_nav_digests,
    "REVIEW": handle_nav_review,
    "FIREFLIES": handle_nav_fireflies,
    "FIREFLIES_CLASSIFY": handle_nav_ff_classify,
    "MAINTENANCE": handle_nav_maintenance,
}


async def handle_guide_back(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    target = session.previous_screen or "MAIN"
    handler = SCREEN_HANDLERS.get(target, handle_main_screen)
    await handler(interaction, session)


class ScribeMenuCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        logger.info("ScribeMenuCog loaded.")
        self.bot.add_dynamic_items(MenuButton)
        if not hasattr(self.bot, "menu_registry"):
            self.bot.menu_registry = {}

        self.bot.menu_registry.update({
            "nav_main": handle_main_screen,
            "nav_bundles": handle_nav_bundles,
            "nav_digests": handle_nav_digests,
            "nav_review": handle_nav_review,
            "nav_fireflies": handle_nav_fireflies,
            "nav_ff_classify": handle_nav_ff_classify,
            "nav_maintenance": handle_nav_maintenance,
            "guide_show": handle_guide_show,
            "guide_back": handle_guide_back,
            "dm_artifact": handle_dm_artifact,
            "sync_now": handle_sync_now,
            "bundle_set_profile": handle_bundle_set_profile,
            "bundle_set_tier": handle_bundle_set_tier,
            "bundle_set_since": handle_bundle_set_since,
            "bundle_toggle_resync": handle_bundle_toggle_resync,
            "bundle_build": handle_bundle_build,
            "digest_set_source": handle_digest_set_source,
            "digest_set_month": handle_digest_set_month,
            "digest_run": handle_digest_run,
            "review_action": handle_review_action,
            "ff_sync": handle_ff_sync,
            "ff_classify_skip": handle_ff_classify_skip,
            "ff_set_tier": handle_ff_set_tier,
            "ff_prune_preview": handle_ff_prune_preview,
            "ff_prune_exec": handle_ff_prune_exec,
            "maint_rebuild_guide": handle_maint_rebuild_guide,
            "maint_summarize_all": handle_maint_summarize_all,
            "maint_flush_caches": handle_maint_flush_caches,
        })

    async def cog_load(self):
        self.fireflies_poll_task.start()
        self.daily_library_sync_task.start()

    def cog_unload(self):
        self.fireflies_poll_task.cancel()
        self.daily_library_sync_task.cancel()

    @tasks.loop(hours=12)
    async def fireflies_poll_task(self):
        await self.bot.wait_until_ready()
        if not config.FIREFLIES_API_KEY:
            return
        try:
            async with library_sync_lock:
                res = await sync_fireflies()
                await asyncio.to_thread(sync_all_sources)
                await record_fireflies_sync_async(
                    newly_archived=res.newly_archived,
                    rescued=res.rescued_from_pending,
                    pending_count=len(res.pending_untranscribed),
                )

            alert_state = await alert_store.get_async("alert_state") or FirefliesAlertState()
            now = datetime.now(timezone.utc)
            alert_lines: list[str] = []

            if res.quota:
                alert_state.last_quota_minutes = res.quota.minutes_consumed
                if res.quota.minutes_consumed >= config.FIREFLIES_ALERT_MINUTES:
                    last_dt = (
                        datetime.fromisoformat(alert_state.last_quota_alert_at)
                        if alert_state.last_quota_alert_at
                        else None
                    )
                    if not last_dt or (now - last_dt) >= timedelta(hours=24):
                        alert_lines.append(
                            f"⚠️ **Fireflies Quota Alert:** `{res.quota.minutes_consumed:.1f} / "
                            f"{config.FIREFLIES_QUOTA_MINUTES} min` used. Run `/onm-scribe` → **🎙️ Fireflies** "
                            "for one-click pruning of verified archives."
                        )
                        alert_state.last_quota_alert_at = now.isoformat()

            current_pending_ids = {p.recording_id for p in res.pending_untranscribed}
            new_pending = [p for p in res.pending_untranscribed if p.recording_id not in set(alert_state.alerted_pending_ids)]
            if new_pending:
                alert_lines.append("⏳ **Meetings Waiting for Manual Fireflies Transcription:**")
                for p in new_pending[:5]:
                    link = f" (<{p.transcript_url}>)" if p.transcript_url else ""
                    alert_lines.append(f"- `{p.date}` {p.title}{link}")
            alert_state.alerted_pending_ids = sorted(current_pending_ids)

            await alert_store.put_async("alert_state", alert_state)

            if alert_lines:
                guild = self.bot.get_guild(config.DISCORD_GUILD_ID)
                leadership_conf = next((c for c in config.DISCORD_CHANNELS if c.key == "leadership"), None)
                if guild and leadership_conf:
                    chan = resolve_text_channel(guild, leadership_conf.channel_id, leadership_conf.channel_name)
                    if chan:
                        await chan.send("\n".join(alert_lines))
        except Exception as e:
            logger.error(f"Periodic Fireflies sync/alert check failed: {e}")

    @tasks.loop(hours=24)
    async def daily_library_sync_task(self):
        await self.bot.wait_until_ready()
        if self.daily_library_sync_task.current_loop == 0:
            await asyncio.sleep(30)
        try:
            state, _, _ = await run_full_library_sync(
                bot_client=self.bot,
                lookback_months=6,
                force=True,
                max_age_minutes=SYNC_FRESHNESS_MINUTES,
            )
            pruned_sessions = await asyncio.to_thread(_prune_expired_ui_sessions, 7)
            logger.info(
                f"Daily library sync finished ({state.last_sync_summary}); "
                f"{pruned_sessions} old UI session(s) pruned."
            )
            if config.GEMINI_API_KEY:
                try:
                    lib = ContextLibrary()
                    async with library_sync_lock:
                        await ensure_guide_fresh(lib)
                        summarized = await summarize_stale_transcripts(lib, force=False)
                    if summarized:
                        logger.info(f"Daily auto-summarizer generated {summarized} summary(ies).")
                except Exception as e:
                    logger.warning(f"Daily auto-summarizer stopped: {e}")
        except Exception as e:
            logger.error(f"Daily library sync task failed: {e}")

    @app_commands.command(name="onm-scribe", description="Interactive Context Engine Dashboard & Control Panel.")
    @require_clearance("ec_admin", guild_only=True)
    async def scribe_menu(self, interaction: discord.Interaction):
        try:
            max_tier = get_user_max_tier(interaction) or "ec"
            session = MenuSession(
                session_id=str(uuid.uuid4())[:8],
                bot_id="onm-scribe",
                owner_id=interaction.user.id,
                data_context={"bundle_profile": "compact", "bundle_tier": max_tier, "bundle_since": "all"},
            )
            await session_store.put_async(session.session_id, session)
            await defer_workspace(interaction)
            await handle_main_screen(interaction, session)
        except Exception as e:
            await report_error(interaction, e, "Failed to launch Scribe menu")


async def setup(bot: commands.Bot):
    await bot.add_cog(ScribeMenuCog(bot))
