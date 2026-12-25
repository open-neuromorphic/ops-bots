import asyncio
import logging
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import List
from zoneinfo import ZoneInfo
import discord

import config
from models.onr import WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from models.social import PlatformPublishState, WeeklyVideoEdition
from pipeline.onr.handoff import determine_tier
from pipeline.onr.orchestrator import onr_papers_store, onr_stats_store, resolve_discussion_channel
from services.arxiv import clean_latex, format_license_uri, is_permissive_open_license
from services.state_store import TypedStateStore
from utils.discord_utils import resolve_text_channel

logger = logging.getLogger(__name__)

FEED_STATUSES = {"proposed", "active", "completed", "expired"}
social_editions_store = TypedStateStore(WeeklyVideoEdition, "social_editions")


def format_authors_display(authors: List[str]) -> str:
    if not authors:
        return "Unknown"
    if len(authors) > 3:
        return f"{authors[0]}, et al."
    return ", ".join(authors)


def rank_weekly_items(items: List[WeeklyTopPaperItem], limit: int) -> List[WeeklyTopPaperItem]:
    sorted_items = sorted(
        items,
        key=lambda x: (x.flame_count, x.thread_messages, x.proposed_at),
        reverse=True,
    )
    top_items = sorted_items[:limit]
    for idx, item in enumerate(top_items, start=1):
        item.rank = idx
    return top_items


def get_tuesday_cohort_bounds(
    reference_dt: datetime | None = None,
    window_days: int = 7,
    visibility_days: int = 7,
    target_weekday: int = 1,
    grace_minutes: int = 30,
) -> tuple[datetime, datetime, str]:
    """
    Computes DST-safe [T - 14d, T - 7d) bounds anchored to the most recent completed
    target_weekday poll + grace_minutes so papers posted during the poll window never
    slip between adjacent weeks and every paper has >= visibility_days of exposure.
    Returns (start_utc, end_utc, edition_id).
    """
    tz = ZoneInfo(config.ONR_POLL_TIMEZONE)
    hour_str, minute_str = config.ONR_POLL_TIME.split(":")
    poll_tod = dt_time(hour=int(hour_str), minute=int(minute_str))

    if reference_dt is None:
        ref_local = datetime.now(tz)
    elif reference_dt.tzinfo is None:
        ref_local = reference_dt.replace(tzinfo=timezone.utc).astimezone(tz)
    else:
        ref_local = reference_dt.astimezone(tz)

    days_since_target = (ref_local.weekday() - target_weekday) % 7
    edition_date = ref_local.date() - timedelta(days=days_since_target)
    if days_since_target == 0 and ref_local.time() < poll_tod:
        edition_date -= timedelta(days=7)

    end_local = datetime.combine(
        edition_date - timedelta(days=visibility_days), poll_tod, tzinfo=tz
    ) + timedelta(minutes=grace_minutes)
    start_local = datetime.combine(
        edition_date - timedelta(days=visibility_days + window_days), poll_tod, tzinfo=tz
    ) + timedelta(minutes=grace_minutes)

    return (
        start_local.astimezone(timezone.utc),
        end_local.astimezone(timezone.utc),
        edition_date.isoformat(),
    )


async def _fetch_live_flame_count(channel: discord.TextChannel, message_id: int, fallback: int) -> int:
    try:
        msg = await channel.fetch_message(message_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
        logger.debug(f"Could not fetch message {message_id} for live flame count: {e}")
        return fallback

    fire_reaction = next((r for r in msg.reactions if str(r.emoji) == "🔥"), None)
    if fire_reaction is None or fire_reaction.count == 0:
        return 0
    if fire_reaction.count == 1 and fire_reaction.me:
        return 0

    try:
        voters = [u async for u in fire_reaction.users() if not u.bot]
        return len(voters)
    except (discord.Forbidden, discord.HTTPException):
        return max(0, fire_reaction.count - (1 if fire_reaction.me else 0))


async def _fetch_live_thread_stats(
    guild: discord.Guild, thread_id: int, fallback_msgs: int, fallback_participants: int
) -> tuple[int, int]:
    try:
        thread = guild.get_thread(thread_id) or await guild.fetch_channel(thread_id)
        if not thread:
            return fallback_msgs, fallback_participants
        msgs = [m async for m in thread.history(limit=200) if not m.author.bot]
        return len(msgs), len({m.author.name for m in msgs})
    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
        logger.debug(f"Could not fetch live thread stats for {thread_id}: {e}")
        return fallback_msgs, fallback_participants


async def build_weekly_top_papers_export(
    guild: discord.Guild,
    days: int = 7,
    limit: int = 5,
    min_age_days: int = 0,
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
    exclude_arxiv_ids: set[str] | None = None,
    permissive_only: bool = True,
    now: datetime | None = None,
) -> WeeklyTopPapersExport:
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    if start_utc is not None and end_utc is not None:
        win_start = start_utc.astimezone(timezone.utc)
        win_end = end_utc.astimezone(timezone.utc)
        exclusive_end = True
    else:
        win_end = ref - timedelta(days=min_age_days)
        win_start = win_end - timedelta(days=days)
        exclusive_end = min_age_days > 0

    channel = resolve_text_channel(guild, config.ONR_RESEARCH_CHANNEL)
    channel_id = channel.id if channel else 0
    channel_name = channel.name if channel else str(config.ONR_RESEARCH_CHANNEL)

    disc_chan = resolve_discussion_channel(guild)
    disc_name = getattr(disc_chan, "name", None)
    if not isinstance(disc_name, str):
        disc_name = None
    if not disc_name and isinstance(config.ONR_DISCUSSION_CHANNEL, str) and not config.ONR_DISCUSSION_CHANNEL.isdigit():
        disc_name = config.ONR_DISCUSSION_CHANNEL

    all_states = await onr_stats_store.list_all_async()
    excluded = exclude_arxiv_ids or set()
    candidates: List[WeeklyTopPaperItem] = []

    for state in all_states:
        if state.arxiv_id == "latest_paper" or state.status not in FEED_STATUSES or state.arxiv_id in excluded:
            continue

        try:
            proposed_dt = datetime.fromisoformat(state.proposed_at.replace("Z", "+00:00"))
            if proposed_dt.tzinfo is None:
                proposed_dt = proposed_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

        if proposed_dt < win_start:
            continue
        if exclusive_end and proposed_dt >= win_end:
            continue
        if not exclusive_end and proposed_dt > win_end:
            continue

        paper = await onr_papers_store.get_async(state.arxiv_id)
        if not paper:
            continue
        if permissive_only and not is_permissive_open_license(paper.license):
            continue

        flame_count = await _fetch_live_flame_count(channel, state.message_id, state.thumbs_up) if channel else state.thumbs_up

        thread_messages = state.thread_messages
        participant_count = len(state.participants)
        if state.status == "active" and state.thread_id:
            thread_messages, participant_count = await _fetch_live_thread_stats(
                guild, state.thread_id, thread_messages, participant_count
            )

        message_url = f"https://discord.com/channels/{guild.id}/{channel_id}/{state.message_id}" if channel_id else None
        thread_url = f"https://discord.com/channels/{guild.id}/{state.thread_id}" if state.thread_id else None

        candidates.append(
            WeeklyTopPaperItem(
                arxiv_id=paper.arxiv_id,
                title=clean_latex(paper.title),
                authors=paper.authors,
                authors_display=format_authors_display(paper.authors),
                abstract=paper.summary,
                url=paper.url,
                pdf_url=paper.pdf_url,
                published_date=paper.published_date,
                license=paper.license,
                license_display=format_license_uri(paper.license),
                onr_tier=determine_tier(paper.license),
                poster=paper.submitted_by,
                proposed_at=state.proposed_at,
                status=state.status,
                message_id=state.message_id,
                message_url=message_url,
                thread_id=state.thread_id,
                thread_url=thread_url,
                flame_count=flame_count,
                thread_messages=thread_messages,
                participant_count=participant_count,
                engagement_display=f"🔥 {flame_count} Votes | 💬 {thread_messages} Comments",
            )
        )

    ranked = rank_weekly_items(candidates, limit=limit)

    return WeeklyTopPapersExport(
        note="Weekly ONR permissive open-access papers export (excludes NC/ND). Flame counts exclude bot placeholder reactions.",
        generated_at=ref.isoformat(),
        window=WeeklyWindow(
            days=days,
            min_age_days=min_age_days,
            start_utc=win_start.isoformat(),
            end_utc=win_end.isoformat(),
        ),
        guild_id=guild.id,
        channel_id=channel_id,
        channel_name=channel_name,
        discussion_channel_name=disc_name,
        discussion_duration_hours=config.ONR_DISCUSSION_HOURS,
        total_candidates_in_window=len(candidates),
        limit=limit,
        items=ranked,
    )


async def ensure_tuesday_video_edition(
    guild: discord.Guild,
    now: datetime | None = None,
    force: bool = False,
    limit: int = 5,
) -> WeeklyVideoEdition | None:
    """
    Exports the current Tuesday [T-14d, T-7d) cohort and queues a WeeklyVideoEdition
    in STATE_DIR/social_editions/ for onm-content-ops to render and review.
    Returns None if the edition already exists and force=False.
    """
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    start_utc, end_utc, edition_id = get_tuesday_cohort_bounds(reference_dt=ref)

    if not force:
        existing = await social_editions_store.get_async(edition_id)
        if existing is not None:
            return None

    prior_editions = await social_editions_store.list_all_async()
    previously_featured = {
        arxiv_id
        for ed in prior_editions
        if ed.edition_id != edition_id
        for arxiv_id in ed.featured_arxiv_ids
    }

    export = await build_weekly_top_papers_export(
        guild,
        days=7,
        limit=limit,
        min_age_days=7,
        start_utc=start_utc,
        end_utc=end_utc,
        exclude_arxiv_ids=previously_featured,
        permissive_only=True,
        now=ref,
    )

    export_path = Path(config.SOCIAL_VIDEOS_DIR) / edition_id / "top5_export.json"
    await asyncio.to_thread(export_path.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(export_path.write_text, export.model_dump_json(indent=2), encoding="utf-8")

    featured_ids = [item.arxiv_id for item in export.items]
    if featured_ids:
        target_platforms = list(dict.fromkeys(config.SOCIAL_VIDEO_PLATFORMS)) or ["linkedin"]
        edition = WeeklyVideoEdition(
            edition_id=edition_id,
            created_at=ref.isoformat(),
            overall_status="data_ready",
            top5_export_path=str(export_path),
            featured_arxiv_ids=featured_ids,
            platforms={plat: PlatformPublishState(status="pending_render") for plat in target_platforms},
        )
    else:
        edition = WeeklyVideoEdition(
            edition_id=edition_id,
            created_at=ref.isoformat(),
            overall_status="skipped",
            top5_export_path=str(export_path),
            featured_arxiv_ids=[],
            platforms={},
        )

    await social_editions_store.put_async(edition_id, edition)
    logger.info(
        f"Queued weekly social edition {edition_id} ({edition.overall_status}, {len(featured_ids)} paper(s))."
    )
    return edition
