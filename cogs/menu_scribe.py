import discord
from discord.ext import commands, tasks
from discord import app_commands
import uuid
import json
import logging
import os
import time
from pathlib import Path
import asyncio
from datetime import datetime, timedelta, timezone

import config
from models.fireflies import FirefliesAlertState, FirefliesOverride, FirefliesPendingRegistry
from models.meta import ThreadEntry, ThreadHistoryNote, load_threads_ledger
from models.requests import ContextBuildRequest
from utils.checks import require_clearance
from utils.discord_utils import report_error, resolve_text_channel, ProgressIndicator
from utils.menu_framework import (
    MenuSession, session_store, ScreenSpec, ButtonSpec,
    render_screen, MenuButton, update_menu_message
)
from context_engine.library_index import ContextLibrary
from context_engine.builder import build_bundle
from services.cache import is_summary_stale
from services.entity_lookup import get_unmapped_entities
from ops.sync_sources import sync_all_sources
from ops.sync_snapshot_docs import sync_snapshots
from pipeline.ingest.discord_history import sync_recent_discord_months
from pipeline.ingest.fireflies import (
    alert_store,
    fetch_quota,
    list_prune_candidates,
    pending_store,
    prune_recordings,
    sync_fireflies,
)
from pipeline.summarize.guide import build_guide_context
from pipeline.summarize.monthly_digest import run_monthly_digest
from pipeline.summarize.transcript import summarize_stale_transcripts

logger = logging.getLogger(__name__)
_library_sync_lock = asyncio.Lock()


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


async def handle_main_screen(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    session.current_screen = "MAIN"
    await session_store.put_async(session.session_id, session)

    queue = await asyncio.to_thread(load_queue)
    queue_count = len(queue)
    queue_label = f"⚖️ Review Queue ({queue_count})" if queue_count > 0 else "⚖️ Review Queue"

    pending_reg = await pending_store.get_async("pending_transcription")
    alert_state = await alert_store.get_async("alert_state")
    pending_count = len(pending_reg.items) if pending_reg else 0
    last_mins = alert_state.last_quota_minutes if alert_state else 0.0

    ff_warn = (last_mins >= config.FIREFLIES_ALERT_MINUTES) or (pending_count > 0)
    if last_mins > 0:
        ff_label = f"🎙️ Fireflies ({last_mins:.0f}/{config.FIREFLIES_QUOTA_MINUTES}m)"
    elif pending_count > 0:
        ff_label = f"🎙️ Fireflies ({pending_count} pending)"
    else:
        ff_label = "🎙️ Fireflies"

    spec = ScreenSpec(
        content="📊 **Context Engine Control Panel**\n\nSelect a module below to manage the AI library and system state.",
        buttons=[
            ButtonSpec(label="📥 Bundles & Summaries", action="nav_bundles", style=discord.ButtonStyle.primary, row=0),
            ButtonSpec(label=queue_label, action="nav_review", style=discord.ButtonStyle.success if queue_count > 0 else discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="⚙️ System Settings", action="nav_settings", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label=ff_label, action="nav_fireflies", style=discord.ButtonStyle.danger if ff_warn else discord.ButtonStyle.secondary, row=1),
            ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=1),
        ]
    )
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_nav_fireflies(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    session.current_screen = "FIREFLIES"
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

    content = "🎙️ **Fireflies Transcript & Quota Manager**\n\n"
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

    ff_log = session.data_context.get("ff_log")
    if ff_log:
        content += f"\n**Last Action:**\n```text\n{ff_log}\n```"

    api_disabled = not bool(config.FIREFLIES_API_KEY)
    buttons = [
        ButtonSpec(label="◀ Back", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔄 Sync Fireflies", action="ff_sync", style=discord.ButtonStyle.primary, row=0, disabled=api_disabled),
        ButtonSpec(label="🧹 Prune Oldest 5", action="ff_prune_preview", payload="5", style=discord.ButtonStyle.danger, row=1, disabled=api_disabled),
        ButtonSpec(label="🧹 Prune Oldest 10", action="ff_prune_preview", payload="10", style=discord.ButtonStyle.danger, row=1, disabled=api_disabled),
    ]
    if unclassified:
        buttons.append(
            ButtonSpec(label=f"🏷️ Classify Unclassified ({len(unclassified)})", action="nav_ff_classify", style=discord.ButtonStyle.success, row=2)
        )
    spec = ScreenSpec(content=content, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_nav_ff_classify(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    session.current_screen = "FIREFLIES_CLASSIFY"
    lib = ContextLibrary()
    skipped = session.data_context.get("ff_skipped", [])
    unclassified = _get_unclassified_fireflies(lib, skipped)

    if not unclassified:
        session.data_context.pop("ff_skipped", None)
        await session_store.put_async(session.session_id, session)
        spec = ScreenSpec(
            content="🏷️ **Fireflies Classification Triage**\n\n🎉 *No unclassified Fireflies transcripts remaining!*",
            buttons=[ButtonSpec(label="◀ Back", action="nav_fireflies", style=discord.ButtonStyle.secondary, row=0)],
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
        f"🏷️ **Fireflies Classification Triage** ({len(unclassified)} remaining)\n\n"
        f"**Title:** {entry.title}\n"
        f"**Date:** `{entry.date}` | **ID:** `{rec_id}`\n"
    )
    if excerpt:
        content += f"\n**Preview:**\n```text\n{excerpt}\n```"

    buttons = [
        ButtonSpec(label="◀ Back", action="nav_fireflies", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="⏭️ Skip", action="ff_classify_skip", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🧪 ONR (onr_dev)", action="ff_set_tier", payload="onr_dev", style=discord.ButtonStyle.primary, row=1),
        ButtonSpec(label="🤝 Volunteer", action="ff_set_tier", payload="volunteer", style=discord.ButtonStyle.success, row=1),
        ButtonSpec(label="🔒 Confirm EC", action="ff_set_tier", payload="ec", style=discord.ButtonStyle.secondary, row=1),
        ButtonSpec(label="🚫 Exclude", action="ff_set_tier", payload="exclude", style=discord.ButtonStyle.danger, row=1),
    ]
    spec = ScreenSpec(content=content, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_ff_classify_skip(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    entry_id = session.data_context.get("ff_classify_id")
    if entry_id:
        skipped = session.data_context.setdefault("ff_skipped", [])
        if entry_id not in skipped:
            skipped.append(entry_id)
    await handle_nav_ff_classify(interaction, session)


async def handle_ff_set_tier(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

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
        async with _library_sync_lock:
            await asyncio.to_thread(_save_fireflies_override, rec_id, ov)
            await asyncio.to_thread(sync_all_sources)
        session.data_context["ff_log"] = f"Classified {rec_id} -> {payload}"

    await handle_nav_ff_classify(interaction, session)


async def handle_ff_sync(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    try:
        async with _library_sync_lock:
            res = await sync_fireflies()
            updated, skipped, _ = await asyncio.to_thread(sync_all_sources)
        q_str = f"{res.quota.minutes_consumed:.1f}/{config.FIREFLIES_QUOTA_MINUTES}m" if res.quota else "n/a"
        session.data_context["ff_log"] = (
            f"Sync complete | Quota: {q_str}\n"
            f"Newly archived: {res.newly_archived} | Rescued pending: {res.rescued_from_pending}\n"
            f"Pending empty: {len(res.pending_untranscribed)} | Library updated: {updated}"
        )
    except Exception as e:
        session.data_context["ff_log"] = f"❌ Fireflies sync failed: {e}"

    await handle_nav_fireflies(interaction, session)


async def handle_ff_prune_preview(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    limit = int(payload) if payload and payload.isdigit() else 5
    try:
        candidates = await list_prune_candidates(lib=ContextLibrary(), limit=limit)
    except Exception as e:
        session.data_context["ff_log"] = f"❌ Failed to fetch prune candidates: {e}"
        return await handle_nav_fireflies(interaction, session)

    if not candidates:
        session.data_context["ff_log"] = "No verified & indexed Fireflies recordings found to prune."
        return await handle_nav_fireflies(interaction, session)

    session.data_context["ff_prune_ids"] = [c.recording_id for c in candidates]
    session.current_screen = "FIREFLIES_PRUNE"
    await session_store.put_async(session.session_id, session)

    total_mins = sum(c.duration_minutes for c in candidates)
    content = (
        f"🧹 **Confirm Fireflies Prune ({len(candidates)} recordings, ~{total_mins:.1f} min)**\n\n"
        "Every item below is **SHA-256 verified** in `sources/fireflies/` and indexed in `library.json` "
        "with meaningful spoken content. Empty/noise stubs are automatically excluded.\n\n"
    )
    for c in candidates:
        content += f"- `{c.date}` | `{c.duration_minutes:.1f}m` | `[{c.audience_tier}]` **{c.title}**\n"

    buttons = [
        ButtonSpec(label="◀ Cancel", action="nav_fireflies", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="✅ Confirm Delete from Fireflies", action="ff_prune_exec", style=discord.ButtonStyle.danger, row=0),
    ]
    spec = ScreenSpec(content=content, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_ff_prune_exec(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    ids = session.data_context.pop("ff_prune_ids", [])
    await session_store.put_async(session.session_id, session)

    if not ids:
        session.data_context["ff_log"] = "No prune candidates queued."
        return await handle_nav_fireflies(interaction, session)

    try:
        await interaction.edit_original_response(
            content=f"⏳ Deleting {len(ids)} verified recording(s) from Fireflies (paced for API rate limits)...",
            view=None,
        )
    except Exception:
        pass

    try:
        prune_res = await prune_recordings(ids, lib=ContextLibrary())
        session.data_context["ff_log"] = (
            f"Deleted: {len(prune_res.deleted_ids)} (~{prune_res.freed_minutes:.1f}m freed) | "
            f"Skipped: {len(prune_res.skipped)} | Failed: {len(prune_res.failed)}"
        )
    except Exception as e:
        session.data_context["ff_log"] = f"❌ Prune failed: {e}"

    await handle_nav_fireflies(interaction, session)


async def handle_nav_bundles(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    session.current_screen = "BUNDLES"
    await session_store.put_async(session.session_id, session)

    lib = ContextLibrary()
    entries = lib.query()
    total_entries = len(entries)
    unsummarized, stale = 0, 0
    discord_dates = []
    digest_dates = []

    for e in entries:
        if e.source_type == "discord_history":
            discord_dates.append(e.date)
        elif e.source_type == "event_digest":
            digest_dates.append(e.date[:7])
        if e.source_type in ["meeting_transcript", "ec_transcript", "discord_history"] and not e.excluded:
            source_p = Path(e.source_path) if e.source_path else None
            if source_p and source_p.exists():
                if not e.summary_path or not Path(e.summary_path).exists():
                    unsummarized += 1
                elif is_summary_stale(e, source_p):
                    stale += 1

    latest_discord_date = max(discord_dates) if discord_dates else "None"
    latest_digest_month = max(digest_dates) if digest_dates else "None"
    guide_p = Path(config.META_DIR) / "guide_context.md"
    guide_updated = (
        datetime.fromtimestamp(guide_p.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
        if guide_p.exists()
        else "Missing"
    )

    content = "📥 **Bundles & Summaries**\n\n"
    content += f"**Total Library Entries:** `{total_entries}`\n"
    content += f"**Latest Discord Record:** `{latest_discord_date}`\n"
    content += f"**Unsummarized Documents:** `{unsummarized}`\n"
    content += f"**Stale Summaries:** `{stale}`\n"
    content += f"**Context Guide Updated:** `{guide_updated}`\n"
    content += f"**Latest Event Digest:** `{latest_digest_month}`\n"

    bundle_log = session.data_context.get("bundle_log")
    if bundle_log:
        content += f"\n**Last Action:** {bundle_log}\n"

    buttons = [
        ButtonSpec(label="◀ Back", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🧠 Rebuild Guide", action="run_build_guide", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="📜 Run EC Digest", action="run_monthly_digest", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="Compact Bundle", action="req_bundle", payload="compact", style=discord.ButtonStyle.success, row=1),
        ButtonSpec(label="Hybrid Bundle", action="req_bundle", payload="hybrid", style=discord.ButtonStyle.success, row=1),
        ButtonSpec(label="Full Bundle", action="req_bundle", payload="full", style=discord.ButtonStyle.success, row=1),
        ButtonSpec(label=f"🤖 Run Summarizer ({unsummarized + stale})", action="run_summarizer", style=discord.ButtonStyle.primary, row=2, disabled=(unsummarized + stale == 0))
    ]
    spec = ScreenSpec(content=content, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_run_build_guide(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    steps = ["Load Glossary, Ledger & Recent Transcripts", "Generate guide_context.md"]
    progress = ProgressIndicator(interaction, steps, "Rebuild Context Guide", use_followup=True)
    await progress.update(0, "🟩")
    await progress.update(1, "🟦")

    try:
        path = await build_guide_context(ContextLibrary())
        await progress.update(1, "🟩")
        session.data_context["bundle_log"] = f"✅ Rebuilt `{path.name}`."
        if progress.message:
            await progress.message.edit(content=f"✅ Context guide updated at `{path}`.")
    except Exception as e:
        session.data_context["bundle_log"] = f"❌ Guide rebuild failed: {e}"
        if progress.message:
            try:
                await progress.message.edit(content=session.data_context["bundle_log"])
            except Exception:
                pass

    await handle_nav_bundles(interaction, session)


async def handle_run_monthly_digest(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    lib = ContextLibrary()
    ec_entries = [e for e in lib.query(source_type="ec_transcript") if not e.excluded]
    target_month = ec_entries[0].date[:7] if ec_entries else datetime.now(timezone.utc).strftime("%Y-%m")

    steps = [f"Gather EC Transcripts & GitHub Activity ({target_month})", "Run Digest & Queue Ledger Proposals"]
    progress = ProgressIndicator(interaction, steps, "Monthly EC Digest", use_followup=True)
    await progress.update(0, "🟩")
    await progress.update(1, "🟦")

    try:
        async with _library_sync_lock:
            digest_path, proposed_count = await run_monthly_digest("ec_transcript", target_month, lib)
        await progress.update(1, "🟩")
        if digest_path:
            session.data_context["bundle_log"] = (
                f"✅ Generated `{digest_path.name}` ({proposed_count} ledger proposal(s) queued)."
            )
            if progress.message:
                await progress.message.edit(
                    content=f"✅ Monthly EC Digest for `{target_month}` generated! Queued **{proposed_count}** proposal(s) in Review Queue."
                )
        else:
            session.data_context["bundle_log"] = f"ℹ️ No EC transcripts found for `{target_month}`."
            if progress.message:
                await progress.message.edit(content=session.data_context["bundle_log"])
    except Exception as e:
        session.data_context["bundle_log"] = f"❌ Monthly digest failed: {e}"
        if progress.message:
            try:
                await progress.message.edit(content=session.data_context["bundle_log"])
            except Exception:
                pass

    await handle_nav_bundles(interaction, session)


async def handle_nav_review(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    session.current_screen = "REVIEW"
    await session_store.put_async(session.session_id, session)

    queue = await asyncio.to_thread(load_queue)
    if not queue:
        content = "⚖️ **Review Queue**\n\n🎉 *No pending AI ledger updates to review! You are all caught up.*"
        buttons = [ButtonSpec(label="◀ Back", action="nav_main", style=discord.ButtonStyle.secondary, row=0)]
    else:
        item = queue[0]
        content = "⚖️ **Review Queue**\n"
        content += f"*Item 1 of {len(queue)}*\n\n"
        content += f"**Thread ID:** `{item.get('thread_id')}`\n"
        content += f"**Proposed Status:** `{item.get('status')}`\n"
        content += f"**Source Run:** `{item.get('source_run')}`\n"
        content += f"**History Note:**\n> {item.get('history_note')}\n"

        buttons = [
            ButtonSpec(label="◀ Back", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="✅ Accept", action="review_action", payload="accept", style=discord.ButtonStyle.success, row=1),
            ButtonSpec(label="❌ Reject", action="review_action", payload="reject", style=discord.ButtonStyle.danger, row=1),
            ButtonSpec(label="⏭️ Skip", action="review_action", payload="skip", style=discord.ButtonStyle.secondary, row=1)
        ]

    spec = ScreenSpec(content=content, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_nav_settings(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    session.current_screen = "SETTINGS"
    await session_store.put_async(session.session_id, session)

    unmapped = await asyncio.to_thread(get_unmapped_entities)
    top_unmapped = sorted(unmapped.items(), key=lambda kv: kv[1].get("count", 0), reverse=True)[:5]

    content = "⚙️ **Context Engine Settings**\n\n"
    content += "- **Full System Sync**: Pulls live Discord activity (current & unfinalized prior months), Fireflies transcripts, GitHub snapshot docs, and indexes sources.\n"
    content += "- **Flush Caches**: Clears temporary AI context and pipeline caches.\n"
    content += f"- **Unmapped Entity Aliases Tracked:** `{len(unmapped)}`\n"
    if top_unmapped:
        sample = ", ".join(f"`{name}`" for name, _ in top_unmapped)
        content += f"  *(Top unmapped: {sample})*\n"
    content += "\n"

    sync_log = session.data_context.get("sync_log")
    if sync_log:
        content += f"**Last Action Result:**\n```text\n{sync_log}\n```"

    buttons = [
        ButtonSpec(label="◀ Back", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔄 Run Full System Sync", action="run_full_sync", style=discord.ButtonStyle.primary, row=1),
        ButtonSpec(label="🗑️ Flush All Caches", action="flush_caches", style=discord.ButtonStyle.danger, row=1)
    ]
    spec = ScreenSpec(content=content, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_flush_caches(interaction: discord.Interaction, session: MenuSession, payload: str = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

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
    session.data_context["sync_log"] = f"✅ Flushed {deleted_files} cached pipeline files."
    await handle_nav_settings(interaction, session)


async def _background_build(interaction: discord.Interaction, profile: str):
    try:
        req = ContextBuildRequest(profile=profile, since=None, max_tier="ec")
        lib = ContextLibrary()

        steps = ["Fetch Discord Logs", "Fetch Transcripts", "Fetch GitHub Content", "Compile Bundle"]
        progress = ProgressIndicator(interaction, steps, "Building Context Bundle...", use_followup=True)
        await progress.update(0, "⬛")

        _, filepath, size_bytes = await build_bundle(
            args=req,
            caller_name=f"@{interaction.user.name}",
            lib=lib,
            progress_cb=progress.update
        )
        size_kb = size_bytes / 1024

        file = discord.File(filepath)
        await interaction.user.send(
            content=f"✅ Here is your requested Context Engine Bundle (`{profile}`, {size_kb:.1f} KB):", file=file)
        if progress.message:
            await progress.message.edit(content="✅ Bundle built and delivered to your DMs!")
    except discord.Forbidden:
        logger.warning(f"Could not deliver bundle to {interaction.user.name}; DMs are closed.")
    except Exception as e:
        logger.error(f"Background bundle build failed: {e}")


async def handle_req_bundle(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    interaction.client.loop.create_task(_background_build(interaction, payload or "compact"))


async def handle_run_full_sync(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    steps = [
        "Pull Live Discord Data (Current & Unfinalized Months)",
        "Pull Fireflies Transcripts",
        "Pull GitHub Snapshot Docs",
        "Sync Local Files & Index to Library Schema"
    ]
    progress = ProgressIndicator(interaction, steps, "Full System Sync", use_followup=True)
    await progress.update(0, "🟦")

    combined_logs = []
    async with _library_sync_lock:
        discord_pulled, discord_errors = await sync_recent_discord_months(
            bot_client=interaction.client, lookback_months=6
        )
        for err in discord_errors:
            combined_logs.append(f"❌ Discord error ({err})")
        combined_logs.append(f"✅ Discord: Synced {discord_pulled} channel-month file(s).")
        await progress.update(0, "🟩")
        await progress.update(1, "🟦")

        if config.FIREFLIES_API_KEY:
            try:
                ff_res = await sync_fireflies()
                combined_logs.append(
                    f"✅ Fireflies: +{ff_res.newly_archived} archived, {ff_res.rescued_from_pending} rescued, {len(ff_res.pending_untranscribed)} pending."
                )
            except Exception as e:
                logger.error(f"Fireflies sync failed: {e}")
                combined_logs.append(f"❌ Fireflies error: {e}")
        else:
            combined_logs.append("ℹ️ Fireflies: Skipped (FIREFLIES_API_KEY not configured).")

        await progress.update(1, "🟩")
        await progress.update(2, "🟦")

        gh_updated, gh_skipped, gh_log = await sync_snapshots()
        combined_logs.append(f"✅ GitHub Docs: Synced {gh_updated} files, skipped {gh_skipped}.")

        await progress.update(2, "🟩")
        await progress.update(3, "🟦")

        local_updated, local_skipped, local_log = await asyncio.to_thread(sync_all_sources)
        combined_logs.append(f"✅ Library Sync: {local_updated} records updated, {local_skipped} skipped.")

    await progress.update(3, "🟩")
    if progress.message:
        await progress.message.edit(content="✅ Full system sync complete!")

    final_log_str = "\n".join(combined_logs) + "\n\n--- Sub-Logs ---\n" + gh_log + "\n" + local_log
    if len(final_log_str) > 1500:
        final_log_str = final_log_str[:1500] + "\n...[Truncated]"

    session.data_context["sync_log"] = final_log_str
    await handle_nav_settings(interaction, session)


async def handle_run_summarizer(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    steps = ["Scan for Stale Transcripts", "Run LLM Summarization Pipeline"]
    progress = ProgressIndicator(interaction, steps, "Summarizer Pipeline", use_followup=True)
    await progress.update(0, "🟦")
    lib = ContextLibrary()
    await progress.update(0, "🟩")
    await progress.update(1, "🟦")

    async with _library_sync_lock:
        count = await summarize_stale_transcripts(lib, force=False)
    await progress.update(1, "🟩")
    if progress.message:
        await progress.message.edit(
            content=f"✅ Summarization pipeline complete. Generated new summaries for {count} documents.")
    await handle_nav_bundles(interaction, session)


async def handle_review_action(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    def _apply_review():
        queue = load_queue()
        if not queue:
            return
        item = queue.pop(0)
        if payload == "skip":
            queue.append(item)
            save_queue(queue)
        elif payload == "reject":
            save_queue(queue)
        elif payload == "accept":
            ledger_path = Path(config.META_DIR) / "threads_ledger.json"
            ledger = load_threads_ledger(ledger_path)
            tid = item.get("thread_id")

            if tid not in ledger:
                ledger[tid] = ThreadEntry(
                    title=f"New Thread: {tid}", category="other", status=item.get("status", "active"),
                    summary="AI proposed thread. Needs human summary.", last_updated=item.get("date", ""),
                    last_updated_by_run=item.get("source_run", "")
                )
            entry = ledger[tid]
            if item.get("status"): entry.status = item.get("status")
            if item.get("date"): entry.last_updated = item.get("date")
            if item.get("source_run"): entry.last_updated_by_run = item.get("source_run")

            entry.history.append(ThreadHistoryNote(
                date=item.get("date"), note=item.get("history_note"), source_entry=item.get("source_run")
            ))

            ledger_path.write_text(
                json.dumps({k: v.model_dump(exclude_none=True) for k, v in ledger.items()}, indent=2),
                encoding="utf-8",
            )
            save_queue(queue)

    await asyncio.to_thread(_apply_review)
    await handle_nav_review(interaction, session)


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
            "nav_review": handle_nav_review,
            "nav_settings": handle_nav_settings,
            "nav_fireflies": handle_nav_fireflies,
            "nav_ff_classify": handle_nav_ff_classify,
            "ff_classify_skip": handle_ff_classify_skip,
            "ff_set_tier": handle_ff_set_tier,
            "ff_sync": handle_ff_sync,
            "ff_prune_preview": handle_ff_prune_preview,
            "ff_prune_exec": handle_ff_prune_exec,
            "flush_caches": handle_flush_caches,
            "req_bundle": handle_req_bundle,
            "run_full_sync": handle_run_full_sync,
            "run_summarizer": handle_run_summarizer,
            "run_build_guide": handle_run_build_guide,
            "run_monthly_digest": handle_run_monthly_digest,
            "review_action": handle_review_action,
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
            async with _library_sync_lock:
                res = await sync_fireflies()
                await asyncio.to_thread(sync_all_sources)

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
            async with _library_sync_lock:
                synced_discord, discord_errs = await sync_recent_discord_months(
                    bot_client=self.bot, lookback_months=6
                )
                if discord_errs:
                    logger.warning(f"Daily Discord sync had {len(discord_errs)} error(s): {discord_errs}")
                try:
                    await sync_snapshots()
                except Exception as e:
                    logger.error(f"Daily GitHub snapshot sync failed: {e}")
                updated, skipped, _ = await asyncio.to_thread(sync_all_sources)
                pruned_sessions = await asyncio.to_thread(_prune_expired_ui_sessions, 7)
                logger.info(
                    f"Daily library sync finished: {synced_discord} discord month(s) refreshed, "
                    f"{updated} library entries updated, {skipped} skipped, {pruned_sessions} old UI session(s) pruned."
                )
                if config.GEMINI_API_KEY:
                    try:
                        summarized = await summarize_stale_transcripts(ContextLibrary(), force=False)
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
            session = MenuSession(
                session_id=str(uuid.uuid4())[:8], bot_id="onm-scribe",
                owner_id=interaction.user.id
            )
            await session_store.put_async(session.session_id, session)
            await handle_main_screen(interaction, session)
        except Exception as e:
            await report_error(interaction, e, "Failed to launch Scribe menu")


async def setup(bot: commands.Bot):
    await bot.add_cog(ScribeMenuCog(bot))
