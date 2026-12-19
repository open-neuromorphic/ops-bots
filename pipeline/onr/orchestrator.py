import discord
import logging
import asyncio
from datetime import datetime, timezone, timedelta

import config
from models.onr import ArxivPaper, ONRState
from services.state_store import SQLiteStateStore
from services.arxiv import format_license_uri, clean_latex
from pipeline.onr.scraper import fetch_and_filter_new_papers, onr_papers_store
from pipeline.onr.handoff import compile_handoff_bundle, render_discussion_markdown
from utils.discord_utils import text_to_file, resolve_text_channel

logger = logging.getLogger(__name__)

onr_stats_store = SQLiteStateStore(
    ONRState, "researchbot/onr.db", "onr_stats", legacy_subdir="researchbot/onr_stats"
)
_opening_papers: set[str] = set()

OPEN_ACCESS_POLICY_MSG = (
    "❌ **Proprietary Paper Rejected**\n"
    "This resource is not published under an approved open-access license. Proprietary or default arXiv-only licenses are not shared to the community channel or tracked for engagement.\n\n"
    "**Open Neuromorphic Open Definition:**\n"
    "> We prioritize permissive licenses like **CC BY**, **CC BY-SA**, **MIT**, and **Apache 2.0**.\n"
    "> While we still value and accept resources with Non-Commercial (NC) or No-Derivatives (ND) clauses, we strongly encourage full open access to allow the community to freely build upon your work.\n\n"
    "📖 [Read our full Open Definition Policy](https://open-neuromorphic.org/about/governance/open-definition/)"
)


def resolve_discussion_channel(guild: discord.Guild | None):
    if not guild or not config.ONR_DISCUSSION_CHANNEL:
        return None
    ch = resolve_text_channel(guild, config.ONR_DISCUSSION_CHANNEL)
    if ch:
        return ch
    ident = config.ONR_DISCUSSION_CHANNEL
    if isinstance(ident, int) or (isinstance(ident, str) and ident.strip().isdigit()):
        raw = guild.get_channel(int(ident))
        if isinstance(raw, discord.ForumChannel):
            return raw
    return None


def format_date_with_days_ago(date_str: str) -> str:
    try:
        dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
        days_ago = (datetime.now(timezone.utc) - dt).days
        date_only = date_str.split("T")[0]
        if days_ago == 0:
            return f"{date_only} (Today)"
        elif days_ago == 1:
            return f"{date_only} (1 day ago)"
        else:
            return f"{date_only} ({days_ago} days ago)"
    except Exception:
        return date_str.split("T")[0]


def get_license_display(license_uri: str, is_open: bool) -> str:
    formatted = format_license_uri(license_uri)
    if is_open:
        if license_uri and ("-nc" in license_uri.lower() or "-nd" in license_uri.lower()):
            return f"⚠️ Restricted (**{formatted}**)"
        return f"✅ Open (**{formatted}**)"
    return f"❌ Closed (**{formatted}**)"


def build_paper_embed(
    paper: ArxivPaper,
    discussion_channel: discord.abc.GuildChannel | None = None,
    include_instructions: bool = True,
) -> discord.Embed:
    clean_title_str = clean_latex(paper.title)
    description = f"**Abstract:**\n{paper.summary[:2000]}"
    if include_instructions:
        target_hint = f" in {discussion_channel.mention}" if discussion_channel else ""
        description += (
            f"\n\n*React with 🔥 if you like this paper, or 💬 to open a "
            f"{config.ONR_DISCUSSION_HOURS}-hour discussion thread{target_hint} to create comments!*"
        )

    embed = discord.Embed(
        title=clean_title_str,
        url=paper.url,
        description=description,
        color=discord.Color.teal(),
    )
    authors_val = ", ".join(paper.authors) if paper.authors else "Unknown"
    if len(authors_val) > 1024:
        authors_val = authors_val[:1020] + "..."
    embed.add_field(name="Authors", value=authors_val, inline=False)
    embed.add_field(name="Published", value=format_date_with_days_ago(paper.published_date), inline=True)
    embed.add_field(name="License", value=get_license_display(paper.license, paper.is_open_license), inline=True)
    if paper.pdf_url:
        embed.add_field(name="PDF", value=f"[View PDF]({paper.pdf_url})", inline=True)
    embed.set_footer(text=f"ArXiv ID: {paper.arxiv_id}")
    return embed


async def run_sync_pipeline(bot: discord.Client) -> tuple[int, int]:
    guild = bot.get_guild(config.DISCORD_GUILD_ID)
    if not guild:
        return 0, 0
    channel = resolve_text_channel(guild, config.ONR_RESEARCH_CHANNEL)
    if not channel:
        logger.warning(f"Target ONR channel '{config.ONR_RESEARCH_CHANNEL}' not found.")
        return 0, 0

    posted_count = 0
    try:
        new_papers = await fetch_and_filter_new_papers(
            query=config.ARXIV_CURRENT_QUERY,
            max_results=50,
            skip_cached=True,
        )
        for paper in new_papers:
            await post_paper_to_channel(channel, paper)
            posted_count += 1
    except Exception as e:
        logger.error(f"Error fetching new arXiv papers: {e}")

    updated_count = 0
    try:
        updated_count = await process_state_machine(channel)
    except Exception as e:
        logger.error(f"Error executing state machine: {e}")

    return posted_count, updated_count


async def post_paper_to_channel(channel: discord.TextChannel, paper: ArxivPaper) -> discord.Message:
    discussion_chan = resolve_discussion_channel(channel.guild)
    embed = build_paper_embed(paper, discussion_channel=discussion_chan, include_instructions=True)

    msg = await channel.send(embed=embed)
    await msg.add_reaction("🔥")
    await msg.add_reaction("💬")

    state = ONRState(
        arxiv_id=paper.arxiv_id,
        status="proposed",
        message_id=msg.id,
        proposed_at=datetime.now(timezone.utc).isoformat(),
    )
    await onr_stats_store.put_async(paper.arxiv_id, state)
    return msg


async def open_active_thread(
    state: ONRState,
    msg: discord.Message,
    paper: ArxivPaper,
    fires: int = 0,
    opener: discord.abc.User | None = None,
):
    if state.arxiv_id in _opening_papers or state.status != "proposed":
        return
    _opening_papers.add(state.arxiv_id)

    try:
        persisted = await onr_stats_store.get_async(state.arxiv_id)
        if persisted is not None and persisted.status != "proposed":
            return

        clean_title_str = clean_latex(paper.title)
        thread_name = f"Discussion: {clean_title_str[:50]}"
        opener_line = f"Started by {opener.mention}. " if opener else ""
        opening_msg = (
            f"💬 **Discussion opened!** {opener_line}You have {config.ONR_DISCUSSION_HOURS} hours to review and discuss this paper. "
            f"After {config.ONR_DISCUSSION_HOURS} hours, this thread will be locked, logged, and sent to the moderation team for review.\n\n"
            f"📢 **Note:** Your comments in this thread may be published online in materials meant to promote Open Neuromorphic (ONM) and the research.\n\n"
            f"🔗 [Original Feed Post](<{msg.jump_url}>)"
        )

        discussion_chan = resolve_discussion_channel(msg.guild)
        if config.ONR_DISCUSSION_CHANNEL and not discussion_chan:
            logger.error(
                f"Configured ONR discussion channel '{config.ONR_DISCUSSION_CHANNEL}' not found; falling back to paper feed channel."
            )

        if discussion_chan and discussion_chan.id != msg.channel.id:
            thread_embed = build_paper_embed(paper, discussion_channel=discussion_chan, include_instructions=False)
            if isinstance(discussion_chan, discord.ForumChannel):
                created = await discussion_chan.create_thread(
                    name=thread_name,
                    content=opening_msg,
                    embed=thread_embed,
                    auto_archive_duration=10080,
                )
                thread = created.thread
            else:
                thread = await discussion_chan.create_thread(
                    name=thread_name,
                    type=discord.ChannelType.public_thread,
                    auto_archive_duration=10080,
                )
                await thread.send(content=opening_msg, embed=thread_embed)
        else:
            thread = await msg.create_thread(name=thread_name, auto_archive_duration=10080)
            await thread.send(content=opening_msg)

        state.status = "active"
        state.thread_id = thread.id
        state.thread_created_at = datetime.now(timezone.utc).isoformat()
        state.thumbs_up = max(0, fires)
        await onr_stats_store.put_async(state.arxiv_id, state)

        if discussion_chan and discussion_chan.id != msg.channel.id and msg.embeds:
            try:
                feed_embed = msg.embeds[0].copy() if hasattr(msg.embeds[0], "copy") else msg.embeds[0]
                if len(getattr(feed_embed, "fields", [])) < 25:
                    feed_embed.add_field(
                        name="💬 Discussion Thread",
                        value=f"[Join discussion in #{discussion_chan.name}]({thread.jump_url})",
                        inline=False,
                    )
                    await msg.edit(embed=feed_embed)
            except Exception as e:
                logger.debug(f"Could not update feed post with thread link for {paper.arxiv_id}: {e}")

        announce_embed = discord.Embed(
            title="📡 New Research Discussion Opened!",
            description=(
                f"**Paper:** *{clean_title_str}*\n\n"
                f"**Discussion Thread:** {thread.mention}\n\n"
                f"Come join the conversation and share your thoughts!\n"
                f"*(This discussion will be closed and logged after {config.ONR_DISCUSSION_HOURS} hours)*"
            ),
            color=discord.Color.teal(),
        )

        rev_channel = resolve_text_channel(msg.guild, config.ONR_REVIEWERS_CHANNEL)
        if rev_channel:
            try:
                await rev_channel.send(embed=announce_embed)
            except Exception as e:
                logger.error(f"Failed to send thread announcement to reviewers channel: {e}")

        compact_opened_msg = (
            f"💬 Research discussion opened: [*{clean_title_str}*](<{thread.jump_url}>) "
            f"— join the thread for the next {config.ONR_DISCUSSION_HOURS}h!"
        )
        general_chan = resolve_text_channel(msg.guild, config.ONR_GENERAL_CHANNEL)
        if general_chan and general_chan.id != msg.channel.id and (
            not discussion_chan or general_chan.id != discussion_chan.id
        ):
            try:
                await general_chan.send(content=compact_opened_msg)
                logger.info(f"Sent one-line thread invitation to #{general_chan.name} for {paper.arxiv_id}")
            except Exception as e:
                logger.error(f"Failed to send thread invitation to #{general_chan.name}: {e}")
        elif not general_chan:
            logger.warning(f"General announcement channel '{config.ONR_GENERAL_CHANNEL}' not found.")

        notified_ids = set()
        if opener and not opener.bot:
            try:
                await opener.send(
                    f"💬 **Discussion Opened!**\n"
                    f"Your discussion thread for **{clean_title_str}** is now open for the next {config.ONR_DISCUSSION_HOURS} hours.\n\n"
                    f"Join and post your comments here: {thread.jump_url}"
                )
                notified_ids.add(opener.id)
            except discord.Forbidden:
                logger.debug(f"Could not DM {opener.name}, DMs disabled.")

        try:
            for reaction in msg.reactions:
                if str(reaction.emoji) == "💬":
                    async for user in reaction.users():
                        if not user.bot and user.id not in notified_ids:
                            try:
                                await user.send(
                                    f"💬 **Discussion Opened!**\n"
                                    f"A discussion thread for **{clean_title_str}** is now open for the next {config.ONR_DISCUSSION_HOURS} hours.\n\n"
                                    f"Join and post your comments here: {thread.jump_url}"
                                )
                                notified_ids.add(user.id)
                            except discord.Forbidden:
                                logger.debug(f"Could not DM {user.name}, DMs disabled.")
        except Exception as e:
            logger.error(f"Error sending DMs to discussion starters for {paper.arxiv_id}: {e}")
    finally:
        _opening_papers.discard(state.arxiv_id)


async def process_state_machine(channel: discord.TextChannel) -> int:
    processed_count = 0
    now = datetime.now(timezone.utc)
    active_states = await onr_stats_store.list_by_status_async(["proposed", "active"])

    for state in active_states:
        if state.arxiv_id == "latest_paper":
            continue

        try:
            msg = await channel.fetch_message(state.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as e:
            logger.debug(f"Could not fetch feed message {state.message_id} for {state.arxiv_id}: {e}")
            continue

        fires = max(0, next((r.count - (1 if r.me else 0) for r in msg.reactions if str(r.emoji) == "🔥"), 0))
        comments_react = max(0, next((r.count - (1 if r.me else 0) for r in msg.reactions if str(r.emoji) == "💬"), 0))
        thumbs_changed = fires != state.thumbs_up
        state.thumbs_up = fires

        paper = await onr_papers_store.get_async(state.arxiv_id)
        if not paper:
            continue

        if state.status == "proposed":
            proposed_dt = datetime.fromisoformat(state.proposed_at.replace('Z', '+00:00'))
            if comments_react >= 1:
                await open_active_thread(state, msg, paper, fires)
            elif now > proposed_dt + timedelta(days=config.ONR_PROPOSAL_DAYS):
                state.status = "expired"
                await onr_stats_store.put_async(state.arxiv_id, state)
                try:
                    kwargs = {
                        "content": "⌛ **Discussion window closed.** No discussion thread was opened for this paper within the proposal window."
                    }
                    if msg.embeds:
                        embed = msg.embeds[0]
                        embed.color = discord.Color.dark_grey()
                        embed.set_footer(text="Discussion window closed (Expired).")
                        kwargs["embed"] = embed
                    await msg.edit(**kwargs)
                    try:
                        await msg.clear_reaction("💬")
                    except discord.Forbidden:
                        await msg.remove_reaction("💬", channel.guild.me)
                except Exception as e:
                    logger.warning(f"Could not update expired message UI for {state.arxiv_id}: {e}")
            elif thumbs_changed:
                await onr_stats_store.put_async(state.arxiv_id, state)

        elif state.status == "active" and state.thread_created_at:
            created_dt = datetime.fromisoformat(state.thread_created_at.replace('Z', '+00:00'))
            if now >= created_dt + timedelta(hours=config.ONR_DISCUSSION_HOURS):
                try:
                    thread = await channel.guild.fetch_channel(state.thread_id)

                    msgs = [m async for m in thread.history(limit=None, oldest_first=True)]
                    user_msgs = [m for m in msgs if not m.author.bot]

                    state.participants = list(set([m.author.name for m in user_msgs]))
                    state.thread_messages = len(user_msgs)

                    if not user_msgs:
                        await thread.send("⏰ **Time is up!** No community discussion occurred in this thread. Archiving without review.")
                        await thread.edit(archived=True, locked=True)
                        state.status = "expired"
                    else:
                        await thread.send("⏰ **Time is up!** Logging this discussion for the Research Registry...")
                        await thread.edit(archived=True, locked=True)

                        _, metrics, discussion_log = compile_handoff_bundle(paper, state, user_msgs)

                        rev_channel = resolve_text_channel(channel.guild, config.ONR_REVIEWERS_CHANNEL)
                        if rev_channel:
                            md_text = render_discussion_markdown(paper, state, metrics, discussion_log)
                            md_file = text_to_file(md_text, f"{paper.arxiv_id}_discussion.md")

                            await rev_channel.send(
                                content=(
                                    f"🚨 **New ONR Handoff Ready!**\n"
                                    f"**Paper:** {clean_latex(paper.title)}\n"
                                    f"**Engagement:** {state.thumbs_up} 🔥 | {state.thread_messages} 💬\n"
                                    f"**Projected Tier:** {'🥇' if metrics.onr_tier == 'Gold' else '🥈'} {metrics.onr_tier}\n\n"
                                    f"The {config.ONR_DISCUSSION_HOURS}-hour discussion window has closed. The thread data has been compiled and saved to disk.\n"
                                    f"*(Awaiting moderation review...)*"
                                ),
                                file=md_file,
                            )
                        state.status = "completed"
                except discord.NotFound:
                    logger.warning(f"Thread {state.thread_id} missing, marking expired.")
                    state.status = "expired"
                except (discord.Forbidden, discord.HTTPException) as e:
                    logger.error(f"Discord error closing thread {state.thread_id} for {state.arxiv_id}: {e}")
                    continue

                await onr_stats_store.put_async(state.arxiv_id, state)
            elif thumbs_changed:
                await onr_stats_store.put_async(state.arxiv_id, state)

        processed_count += 1
        await asyncio.sleep(0)

    return processed_count
