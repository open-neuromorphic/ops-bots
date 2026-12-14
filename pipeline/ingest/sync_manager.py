import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import config
from models.meta import LibrarySyncState
from ops.sync_snapshot_docs import sync_snapshots
from ops.sync_sources import sync_all_sources
from pipeline.ingest.discord_history import sync_recent_discord_months
from pipeline.ingest.fireflies import sync_fireflies
from services.state_store import TypedStateStore

logger = logging.getLogger(__name__)

SYNC_STATE_KEY = "library_sync_state"
sync_status_store = TypedStateStore(LibrarySyncState, "scribe")
library_sync_lock = asyncio.Lock()


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def is_sync_fresh_state(
    state: LibrarySyncState | None,
    max_age_minutes: int = 20,
    now: datetime | None = None,
) -> tuple[bool, int | None]:
    if not state or not state.last_full_sync_at:
        return False, None
    last_dt = _parse_iso_utc(state.last_full_sync_at)
    if last_dt is None:
        return False, None
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    elapsed_sec = max(0.0, (ref - last_dt).total_seconds())
    age_minutes = int(elapsed_sec // 60)
    return elapsed_sec <= (max_age_minutes * 60), age_minutes


async def get_sync_status_async() -> LibrarySyncState:
    return await sync_status_store.get_async(SYNC_STATE_KEY) or LibrarySyncState()


async def is_sync_fresh_async(
    max_age_minutes: int = 20,
    now: datetime | None = None,
) -> tuple[bool, int | None]:
    state = await get_sync_status_async()
    return is_sync_fresh_state(state, max_age_minutes=max_age_minutes, now=now)


async def record_fireflies_sync_async(
    newly_archived: int = 0,
    rescued: int = 0,
    pending_count: int = 0,
) -> LibrarySyncState:
    state = await get_sync_status_async()
    state.last_fireflies_sync_at = datetime.now(timezone.utc).isoformat()
    state.fireflies_newly_archived = newly_archived + rescued
    state.last_sync_summary = (
        f"Fireflies: +{newly_archived} archived, {rescued} rescued, {pending_count} pending"
    )
    await sync_status_store.put_async(SYNC_STATE_KEY, state)
    return state


async def run_full_library_sync(
    bot_client: Any = None,
    lookback_months: int = 6,
    force: bool = False,
    max_age_minutes: int = 20,
    progress_cb: Callable[[int, str], Awaitable[None]] | None = None,
) -> tuple[LibrarySyncState, bool, str]:
    """
    Runs Discord, Fireflies, GitHub snapshot, and library.json sync under a shared lock.
    Returns (LibrarySyncState, skipped_as_fresh, log_text).
    """
    async with library_sync_lock:
        state = await get_sync_status_async()
        if not force:
            fresh, age_min = is_sync_fresh_state(state, max_age_minutes=max_age_minutes)
            if fresh:
                msg = f"Skipped full sync (last completed {age_min}m ago; within {max_age_minutes}m freshness window)."
                return state, True, msg

        now_iso = datetime.now(timezone.utc).isoformat()
        logs: list[str] = []

        discord_pulled = 0
        discord_ok = True
        if progress_cb:
            await progress_cb(0, "Discord logs")
        try:
            discord_pulled, discord_errors = await sync_recent_discord_months(
                bot_client=bot_client, lookback_months=lookback_months
            )
            for err in discord_errors:
                logs.append(f"❌ Discord error ({err})")
            if discord_errors:
                discord_ok = False
            else:
                state.last_discord_sync_at = now_iso
            logs.append(f"✅ Discord: Synced {discord_pulled} channel-month file(s).")
        except Exception as e:
            discord_ok = False
            logger.error(f"Discord sync failed: {e}")
            logs.append(f"❌ Discord error: {e}")

        ff_archived = 0
        ff_ok = True
        if progress_cb:
            await progress_cb(1, "Fireflies")
        if config.FIREFLIES_API_KEY:
            try:
                ff_res = await sync_fireflies()
                ff_archived = ff_res.newly_archived + ff_res.rescued_from_pending
                state.last_fireflies_sync_at = now_iso
                logs.append(
                    f"✅ Fireflies: +{ff_res.newly_archived} archived, {ff_res.rescued_from_pending} rescued, "
                    f"{len(ff_res.pending_untranscribed)} pending."
                )
            except Exception as e:
                ff_ok = False
                logger.error(f"Fireflies sync failed: {e}")
                logs.append(f"❌ Fireflies error: {e}")
        else:
            logs.append("ℹ️ Fireflies: Skipped (FIREFLIES_API_KEY not configured).")

        gh_updated = 0
        gh_ok = True
        gh_log = ""
        if progress_cb:
            await progress_cb(2, "GitHub snapshots")
        try:
            gh_updated, gh_skipped, gh_log = await sync_snapshots()
            state.last_github_sync_at = now_iso
            logs.append(f"✅ GitHub Docs: Synced {gh_updated} files, skipped {gh_skipped}.")
        except Exception as e:
            gh_ok = False
            logger.error(f"GitHub snapshot sync failed: {e}")
            logs.append(f"❌ GitHub error: {e}")

        local_updated = 0
        local_ok = True
        local_log = ""
        if progress_cb:
            await progress_cb(3, "Indexing library.json")
        try:
            local_updated, local_skipped, local_log = await asyncio.to_thread(sync_all_sources)
            logs.append(f"✅ Library Index: {local_updated} records updated, {local_skipped} skipped.")
        except Exception as e:
            local_ok = False
            logger.error(f"Library index sync failed: {e}")
            logs.append(f"❌ Library Index error: {e}")

        state.discord_months_refreshed = discord_pulled
        state.fireflies_newly_archived = ff_archived
        state.github_updated = gh_updated
        state.library_updated = local_updated
        state.last_sync_summary = (
            f"Discord: {discord_pulled} | Fireflies: +{ff_archived} | GitHub: {gh_updated} | Index: {local_updated}"
        )
        if discord_ok and ff_ok and gh_ok and local_ok:
            state.last_full_sync_at = now_iso

        await sync_status_store.put_async(SYNC_STATE_KEY, state)

        sub_logs = "\n".join(part for part in (gh_log, local_log) if part)
        full_log = "\n".join(logs)
        if sub_logs:
            full_log += f"\n\n--- Sub-Logs ---\n{sub_logs}"
        return state, False, full_log
