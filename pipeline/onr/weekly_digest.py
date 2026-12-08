import logging
from datetime import datetime, timedelta, timezone
from typing import List
import discord

import config
from models.onr import WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from pipeline.onr.handoff import determine_tier
from pipeline.onr.orchestrator import onr_papers_store, onr_stats_store
from services.arxiv import clean_latex, format_license_uri
from utils.discord_utils import resolve_text_channel

logger = logging.getLogger(__name__)

FEED_STATUSES = {"proposed", "active", "completed", "expired"}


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


async def _fetch_live_thread_stats(guild: discord.Guild, thread_id: int, fallback_msgs: int, fallback_participants: int) -> tuple[int, int]:
    try:
        thread = guild.get_thread(thread_id) or await guild.fetch_channel(thread_id)
        if not thread:
            return fallback_msgs, fallback_participants
        msgs = [m async for m in thread.history(limit=200) if not m.author.bot]
        return len(msgs), len({m.author.name for m in msgs})
    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
        logger.debug(f"Could not fetch live thread stats for {thread_id}: {e}")
        return fallback_msgs, fallback_participants


async def build_weekly_top_papers_export(guild: discord.Guild, days: int = 7, limit: int = 5) -> WeeklyTopPapersExport:
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)

    channel = resolve_text_channel(guild, config.ONR_RESEARCH_CHANNEL)
    channel_id = channel.id if channel else 0
    channel_name = channel.name if channel else str(config.ONR_RESEARCH_CHANNEL)

    all_states = await onr_stats_store.list_all_async()
    candidates: List[WeeklyTopPaperItem] = []

    for state in all_states:
        if state.arxiv_id == "latest_paper" or state.status not in FEED_STATUSES:
            continue

        try:
            proposed_dt = datetime.fromisoformat(state.proposed_at.replace("Z", "+00:00"))
            if proposed_dt.tzinfo is None:
                proposed_dt = proposed_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

        if proposed_dt < cutoff:
            continue

        paper = await onr_papers_store.get_async(state.arxiv_id)
        if not paper:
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
        note="Debug JSON dump for local development and image/video template testing. Flame counts exclude bot placeholder reactions.",
        generated_at=now.isoformat(),
        window=WeeklyWindow(days=days, start_utc=cutoff.isoformat(), end_utc=now.isoformat()),
        guild_id=guild.id,
        channel_id=channel_id,
        channel_name=channel_name,
        total_candidates_in_window=len(candidates),
        limit=limit,
        items=ranked,
    )