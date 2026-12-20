import asyncio
import logging
import re
import urllib.parse
from datetime import datetime, timedelta, timezone, time as dt_time
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from models.onr import ArxivPaper, ONRState
from pipeline.onr.handoff import generate_engagement_report
from pipeline.onr.orchestrator import (
    OPEN_ACCESS_POLICY_MSG,
    backfill_feed_buttons,
    build_paper_embed,
    get_license_display,
    onr_papers_store,
    onr_stats_store,
    open_active_thread,
    post_paper_to_channel,
    resolve_discussion_channel,
    run_sync_pipeline,
)
from pipeline.onr.scraper import fetch_and_filter_new_papers
from pipeline.onr.weekly_digest import (
    build_weekly_top_papers_export,
    ensure_tuesday_video_edition,
    get_tuesday_cohort_bounds,
    social_editions_store,
)
from services.arxiv import clean_latex
from services.cache import get as cache_get, put as cache_put
from utils.checks import _has_permission, has_any_clearance, require_clearance, resolve_member
from utils.discord_utils import channel_matches, report_error, resolve_text_channel, send_report, text_to_file

logger = logging.getLogger(__name__)

ARXIV_ID_REGEX = re.compile(r"^[0-9]{4}\.[0-9]{4,5}(v[0-9]+)?$|^[a-z\-]+(\.[a-zA-Z]+)?/[0-9]{7}(v[0-9]+)?$")
QA_REVIEW_ROLES = ("ec_admin", "onr_dev", "volunteer_technical")
_processing_submissions: set[str] = set()


def _get_poll_time() -> dt_time:
    hour_str, minute_str = config.ONR_POLL_TIME.split(":")
    return dt_time(
        hour=int(hour_str),
        minute=int(minute_str),
        tzinfo=ZoneInfo(config.ONR_POLL_TIMEZONE),
    )


class ConfirmDiscussionView(discord.ui.View):
    """Ephemeral confirmation dialog before opening an ONR discussion thread and pinging channels."""

    def __init__(self, arxiv_id: str, owner_id: int, feed_message: discord.Message | None = None):
        super().__init__(timeout=120)
        self.arxiv_id = arxiv_id
        self.owner_id = owner_id
        self.feed_message = feed_message

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "❌ This confirmation prompt belongs to another user.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="✅ Yes, Start Discussion", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await interaction.response.defer(ephemeral=True)
            state = await onr_stats_store.get_async(self.arxiv_id)
            paper = await onr_papers_store.get_async(self.arxiv_id)
            if not state or not paper:
                return await interaction.edit_original_response(
                    content="❌ Could not find this paper in the ONR tracker.", view=None
                )

            guild_id = interaction.guild.id if interaction.guild else config.DISCORD_GUILD_ID
            if state.status == "active" and state.thread_id:
                thread_url = f"https://discord.com/channels/{guild_id}/{state.thread_id}"
                return await interaction.edit_original_response(
                    content=f"💬 Someone already opened this discussion! Join here:\n{thread_url}",
                    view=None,
                )
            if state.status != "proposed":
                return await interaction.edit_original_response(
                    content=f"⌛ This paper is no longer open for a new discussion (status: `{state.status}`).",
                    view=None,
                )

            feed_msg = self.feed_message
            feed_chan = resolve_text_channel(interaction.guild, config.ONR_RESEARCH_CHANNEL)
            if feed_chan:
                try:
                    feed_msg = await feed_chan.fetch_message(state.message_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

            if not feed_msg:
                return await interaction.edit_original_response(
                    content="❌ Could not locate the original feed post to start the discussion.",
                    view=None,
                )

            fires = max(
                0,
                next((r.count - (1 if r.me else 0) for r in getattr(feed_msg, "reactions", []) if str(r.emoji) == "🔥"), state.thumbs_up),
            )
            thread = await open_active_thread(
                state, feed_msg, paper, fires=fires, opener=interaction.user, send_opener_dm=False
            )
            if thread is None:
                refreshed = await onr_stats_store.get_async(self.arxiv_id)
                if refreshed and refreshed.thread_id:
                    thread_url = f"https://discord.com/channels/{guild_id}/{refreshed.thread_id}"
                    return await interaction.edit_original_response(
                        content=f"💬 Discussion is already open! Join here:\n{thread_url}",
                        view=None,
                    )
                return await interaction.edit_original_response(
                    content="⏳ Another user is already opening this discussion. Please check the feed post.",
                    view=None,
                )

            await interaction.edit_original_response(
                content=f"✅ **Discussion thread opened!** Head in to kick off the conversation:\n{thread.jump_url}",
                view=None,
            )
        except Exception as e:
            await report_error(interaction, e, f"Failed to start discussion for `{self.arxiv_id}`")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="Cancelled — no discussion thread was started and no notifications were sent.",
            view=None,
        )


class ONRDiscussButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"onr:discuss:(?P<aid>.+)",
):
    """Persistent feed button that opens an ephemeral confirmation before starting an ONR thread."""

    def __init__(self, arxiv_id: str, label: str = "💬 Start Discussion", disabled: bool = False):
        self.arxiv_id = arxiv_id
        super().__init__(
            discord.ui.Button(
                label=label,
                style=discord.ButtonStyle.secondary,
                custom_id=f"onr:discuss:{arxiv_id}"[:100],
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item, match: re.Match[str]):
        return cls(
            arxiv_id=match.group("aid"),
            label=item.label or "💬 Start Discussion",
            disabled=item.disabled,
        )

    async def callback(self, interaction: discord.Interaction):
        try:
            state = await onr_stats_store.get_async(self.arxiv_id)
            paper = await onr_papers_store.get_async(self.arxiv_id)
            if not state or not paper:
                return await interaction.response.send_message(
                    "❌ Could not find this paper in the ONR tracker.", ephemeral=True
                )

            guild_id = interaction.guild.id if interaction.guild else config.DISCORD_GUILD_ID
            if state.status == "active" and state.thread_id:
                thread_url = f"https://discord.com/channels/{guild_id}/{state.thread_id}"
                return await interaction.response.send_message(
                    f"💬 A discussion thread is already open for this paper:\n{thread_url}", ephemeral=True
                )
            if state.status == "completed" and state.thread_id:
                thread_url = f"https://discord.com/channels/{guild_id}/{state.thread_id}"
                return await interaction.response.send_message(
                    f"✅ This paper's discussion has already concluded. Read the archive here:\n{thread_url}",
                    ephemeral=True,
                )
            if state.status != "proposed":
                return await interaction.response.send_message(
                    f"⌛ The discussion window for this paper is closed (status: `{state.status}`).",
                    ephemeral=True,
                )

            disc_chan = resolve_discussion_channel(interaction.guild)
            general_chan = resolve_text_channel(interaction.guild, config.ONR_GENERAL_CHANNEL)
            target_label = disc_chan.mention if disc_chan else "this channel"
            notify_targets = []
            if general_chan:
                notify_targets.append(general_chan.mention)
            notify_targets.append("the research reviewers channel")
            notify_str = " and ".join(notify_targets)

            prompt = (
                f"💬 **Start a {config.ONR_DISCUSSION_HOURS}-hour discussion thread?**\n\n"
                f"**Paper:** *{clean_latex(paper.title)}*\n\n"
                f"Confirming will:\n"
                f"• Open a public discussion thread in {target_label}\n"
                f"• Send an announcement to {notify_str}\n"
                f"• Log discussion comments for ONM *(comments may be featured online to promote ONM & the research)*\n\n"
                f"Are you prepared to kick off the discussion?"
            )
            view = ConfirmDiscussionView(
                arxiv_id=self.arxiv_id,
                owner_id=interaction.user.id,
                feed_message=interaction.message,
            )
            await interaction.response.send_message(content=prompt, view=view, ephemeral=True)
        except Exception as e:
            await report_error(interaction, e, f"Failed to open discussion confirmation for `{self.arxiv_id}`")


class ManualSubmissionView(discord.ui.View):
    def __init__(self, cog=None, disabled: bool = False):
        super().__init__(timeout=None)
        self.cog = cog
        if disabled:
            for child in self.children:
                child.disabled = True

    @classmethod
    def disabled_copy(cls) -> "ManualSubmissionView":
        """Returns a fresh disabled view so the shared persistent singleton is never mutated."""
        return cls(disabled=True)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not has_any_clearance(resolve_member(interaction), *QA_REVIEW_ROLES):
            await interaction.response.send_message(
                "❌ Unauthorized: QA paper review requires `ec_admin`, `onr_dev`, or `volunteer_technical` clearance.",
                ephemeral=True,
            )
            return False
        return True

    def _extract_arxiv_id(self, interaction: discord.Interaction) -> str | None:
        embeds = getattr(interaction.message, "embeds", None) or []
        if not embeds:
            return None
        footer_text = embeds[0].footer.text if embeds[0].footer else ""
        if "ArXiv ID:" not in footer_text:
            return None
        return footer_text.split("ArXiv ID:")[-1].strip() or None

    @discord.ui.button(label="Approve & Post", style=discord.ButtonStyle.green, custom_id="onr_manual_approve")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        arxiv_id = self._extract_arxiv_id(interaction)
        if not arxiv_id:
            return await interaction.response.send_message("❌ Could not extract ArXiv ID from embed.", ephemeral=True)

        if arxiv_id in _processing_submissions:
            return await interaction.response.send_message(
                f"⏳ Paper `{arxiv_id}` is already being processed by another reviewer.", ephemeral=True
            )

        _processing_submissions.add(arxiv_id)
        try:
            await interaction.response.defer(ephemeral=True)
            state = await onr_stats_store.get_async(arxiv_id)
            if state and state.status != "submitted":
                return await interaction.followup.send(
                    f"⚠️ This paper has already been processed (Current status: `{state.status}`).", ephemeral=True
                )

            paper = await onr_papers_store.get_async(arxiv_id)
            if not paper:
                return await interaction.followup.send(
                    "❌ Paper data not found in cache. It may have been purged.", ephemeral=True
                )

            channel = resolve_text_channel(interaction.guild, config.ONR_RESEARCH_CHANNEL)
            if not channel:
                return await interaction.followup.send("❌ Target channel not found.", ephemeral=True)

            await post_paper_to_channel(channel, paper)

            if interaction.message:
                await interaction.message.edit(
                    content=f"✅ Approved and posted to <#{channel.id}> by {interaction.user.mention}.",
                    view=ManualSubmissionView.disabled_copy(),
                )
            await interaction.followup.send(f"✅ Approved `{arxiv_id}` and posted to <#{channel.id}>.", ephemeral=True)
        except Exception as e:
            await report_error(interaction, e, f"Failed to approve paper `{arxiv_id}`")
        finally:
            _processing_submissions.discard(arxiv_id)

    @discord.ui.button(label="Reject", style=discord.ButtonStyle.red, custom_id="onr_manual_reject")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        arxiv_id = self._extract_arxiv_id(interaction)
        if arxiv_id and arxiv_id in _processing_submissions:
            return await interaction.response.send_message(
                f"⏳ Paper `{arxiv_id}` is already being processed by another reviewer.", ephemeral=True
            )

        if arxiv_id:
            _processing_submissions.add(arxiv_id)
        try:
            await interaction.response.defer(ephemeral=True)
            if arxiv_id:
                state = await onr_stats_store.get_async(arxiv_id)
                if state and state.status != "submitted":
                    return await interaction.followup.send(
                        f"⚠️ This paper has already been processed (Current status: `{state.status}`).", ephemeral=True
                    )
                if state:
                    state.status = "rejected"
                    await onr_stats_store.put_async(arxiv_id, state)

            if interaction.message:
                await interaction.message.edit(
                    content=f"❌ Rejected by {interaction.user.mention}.",
                    view=ManualSubmissionView.disabled_copy(),
                )
            await interaction.followup.send("❌ Submission rejected.", ephemeral=True)
        except Exception as e:
            await report_error(interaction, e, "Failed to reject paper")
        finally:
            if arxiv_id:
                _processing_submissions.discard(arxiv_id)


async def submit_arxiv_for_qa(
    guild: discord.Guild | None,
    user: discord.abc.User,
    arxiv_url: str,
) -> tuple[bool, str, ONRState | None]:
    if "arxiv.org/abs/" not in arxiv_url:
        return False, "❌ Please provide a valid `arxiv.org/abs/` URL.", None

    arxiv_id = arxiv_url.split("/abs/")[-1].split("v")[0]
    if not ARXIV_ID_REGEX.match(arxiv_id):
        return False, "❌ The extracted ArXiv ID is invalid.", None

    guild_id = guild.id if guild else config.DISCORD_GUILD_ID
    state = await onr_stats_store.get_async(arxiv_id)
    if state:
        if state.status in ["submitted", "rejected"]:
            chan = resolve_text_channel(guild, config.ONR_REVIEWERS_CHANNEL)
        else:
            chan = resolve_text_channel(guild, config.ONR_RESEARCH_CHANNEL)

        channel_id = chan.id if chan else 0
        msg_link = f"https://discord.com/channels/{guild_id}/{channel_id}/{state.message_id}"
        thread_link = f"https://discord.com/channels/{guild_id}/{state.thread_id}" if state.thread_id else None

        if state.status == "submitted":
            return False, f"⏳ This paper has already been submitted and is currently awaiting QA review here:\n{msg_link}", state
        if state.status == "rejected":
            return False, f"❌ This paper was previously submitted but was rejected by the QA team.\nQA Thread: {msg_link}", state
        if state.status == "proposed":
            return False, f"⚠️ This paper has already been approved and is awaiting discussion in the community feed here:\n{msg_link}", state
        if state.status == "active":
            return False, f"💬 This paper is currently being discussed here:\n{thread_link}", state
        if state.status == "completed":
            return False, f"✅ This paper was already discussed and logged for the registry. You can read the archived thread here:\n{thread_link}", state
        if state.status == "expired":
            return False, f"⌛ This paper was previously submitted but no discussion thread was opened.\nOriginal post: {msg_link}", state

    papers = await fetch_and_filter_new_papers(id_list=arxiv_id)
    if not papers:
        paper_data = await onr_papers_store.get_async(arxiv_id)
        if paper_data and not paper_data.is_open_license:
            from services.arxiv import format_license_uri
            return (
                False,
                f"{OPEN_ACCESS_POLICY_MSG}\n\n*Detected License:* `{format_license_uri(paper_data.license)}`",
                None,
            )
        return False, "❌ Paper not found on arXiv or failed to process.", None

    paper = papers[0]
    paper.submitted_by = user.name

    rev_channel = resolve_text_channel(guild, config.ONR_REVIEWERS_CHANNEL)
    if not rev_channel:
        return False, "❌ Reviewer channel not found.", None

    embed = discord.Embed(
        title=f"Manual Submission: {paper.title}",
        url=paper.url,
        description=f"**Abstract:**\n{paper.summary[:1500]}...\n\n**Submitted by:** {user.mention}",
        color=discord.Color.orange(),
    )
    authors_val = ", ".join(paper.authors) if paper.authors else "Unknown"
    if len(authors_val) > 1024:
        authors_val = authors_val[:1020] + "..."
    embed.add_field(name="Authors", value=authors_val, inline=False)
    embed.add_field(name="License", value=get_license_display(paper.license, paper.is_open_license), inline=True)
    embed.set_footer(text=f"ArXiv ID: {paper.arxiv_id}")

    view = ManualSubmissionView()
    qa_msg = await rev_channel.send(
        content="🚨 **New Manual Paper Submission** requires approval:", embed=embed, view=view
    )

    new_state = ONRState(
        arxiv_id=paper.arxiv_id,
        status="submitted",
        message_id=qa_msg.id,
        proposed_at=datetime.now(timezone.utc).isoformat(),
    )
    await onr_stats_store.put_async(paper.arxiv_id, new_state)
    qa_link = f"https://discord.com/channels/{guild_id}/{rev_channel.id}/{qa_msg.id}"
    return (
        True,
        f"✅ Submitted **{paper.title}** to the QA team for review! ([View QA Post](<{qa_link}>))",
        new_state,
    )


class ONRResearchCog(commands.GroupCog, group_name="onr", group_description="ONR Community Paper Listener"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.bot.add_dynamic_items(ONRDiscussButton)
        logger.info("ONRResearchCog loaded.")
        self.poll_arxiv_task.start()

    async def cog_load(self):
        self.bot.add_view(ManualSubmissionView(self))

    def cog_unload(self):
        self.poll_arxiv_task.cancel()

    async def _maybe_queue_weekly_edition(self, now: datetime | None = None):
        tz = ZoneInfo(config.ONR_POLL_TIMEZONE)
        local_now = now.astimezone(tz) if now else datetime.now(tz)
        weekday = local_now.weekday()
        if weekday not in (1, 2, 3):
            return None

        guild = self.bot.get_guild(config.DISCORD_GUILD_ID)
        if not guild:
            return None

        try:
            if weekday in (2, 3):
                _, _, edition_id = get_tuesday_cohort_bounds(reference_dt=local_now)
                existing = await social_editions_store.get_async(edition_id)
                if existing is not None:
                    return None
                logger.info(f"Tuesday edition {edition_id} missing on weekday={weekday}; running catch-up export.")
            return await ensure_tuesday_video_edition(guild, now=local_now)
        except Exception as e:
            logger.exception(f"Failed to queue Tuesday weekly video edition: {e}")
            return None

    @tasks.loop(time=_get_poll_time())
    async def poll_arxiv_task(self):
        await self.bot.wait_until_ready()
        logger.info(
            f"Starting scheduled daily arXiv polling & state machine check "
            f"(Scheduled: {config.ONR_POLL_TIME} {config.ONR_POLL_TIMEZONE})..."
        )
        try:
            await run_sync_pipeline(self.bot)
            await self._maybe_queue_weekly_edition()
        except Exception as e:
            logger.exception(f"Unhandled error in poll_arxiv_task: {e}")

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        if str(payload.emoji) != "🔥":
            return
        if payload.user_id == self.bot.user.id:
            return

        guild = self.bot.get_guild(config.DISCORD_GUILD_ID)
        if not guild:
            return
        channel = guild.get_channel(payload.channel_id)
        if not channel or not channel_matches(channel, config.ONR_RESEARCH_CHANNEL):
            return

        state = await onr_stats_store.get_by_message_id_async(payload.message_id)
        if not state or state.arxiv_id == "latest_paper":
            return

        try:
            msg = await channel.fetch_message(payload.message_id)
            fires = max(0, next((r.count - (1 if r.me else 0) for r in msg.reactions if str(r.emoji) == "🔥"), 0))
            if state.status in ("proposed", "active") and fires != state.thumbs_up:
                state.thumbs_up = fires
                await onr_stats_store.put_async(state.arxiv_id, state)
        except Exception as e:
            logger.debug(f"Error checking reaction against state {state.arxiv_id}: {e}")

    @app_commands.command(name="recent", description="List the most recent open-source papers matching the ONR query.")
    @app_commands.describe(limit="Number of open papers to show (1-10)", ephemeral="Hide from others? (default: True)")
    async def recent_papers(
        self, interaction: discord.Interaction, limit: app_commands.Range[int, 1, 10] = 5, ephemeral: bool = True
    ):
        await interaction.response.send_message("🔍 Scanning recent arXiv publications...", ephemeral=ephemeral)
        try:
            papers = await fetch_and_filter_new_papers(
                query=config.ARXIV_CURRENT_QUERY, max_results=30, skip_cached=False, save_to_cache=False
            )
            open_papers = papers[:limit]
            if not open_papers:
                return await interaction.edit_original_response(content="❌ No recent open-source papers found.")

            from pipeline.onr.orchestrator import format_date_with_days_ago
            embed = discord.Embed(title="Recent Open-Source Papers", color=discord.Color.blue())
            for p in open_papers:
                authors = ", ".join(p.authors)
                desc = (
                    f"**Authors:** {authors}\n"
                    f"**Published:** {format_date_with_days_ago(p.published_date)}\n"
                    f"**License:** {get_license_display(p.license, p.is_open_license)}\n"
                    f"[View on arXiv]({p.url})"
                )
                if p.pdf_url:
                    desc += f" | [View PDF]({p.pdf_url})"
                embed.add_field(name=p.title, value=desc, inline=False)

            await interaction.edit_original_response(content="✅ Found recent open papers:", embed=embed)
        except Exception as e:
            await report_error(interaction, e, "Failed to retrieve recent papers")

    @app_commands.command(name="sync", description="Manually trigger the arXiv polling and state machine pipeline.")
    @require_clearance("ec_admin", guild_only=True)
    async def sync_arxiv(self, interaction: discord.Interaction):
        try:
            await interaction.response.send_message("⚙️ Starting manual ONR sync... This may take a minute.", ephemeral=True)
            posted, updated = await run_sync_pipeline(self.bot)
            await interaction.edit_original_response(
                content=f"✅ Sync complete!\n- **{posted}** new papers posted.\n- **{updated}** active states processed."
            )
        except Exception as e:
            await report_error(interaction, e, "Failed to run manual ONR sync")

    @app_commands.command(
        name="backfill-buttons",
        description="Attach Start/Join Discussion buttons and clear old 💬 reactions on existing feed posts (Admin).",
    )
    @require_clearance("ec_admin", guild_only=True)
    async def backfill_buttons(self, interaction: discord.Interaction):
        try:
            await interaction.response.defer(ephemeral=True)
            proposed_n, active_n, failed_n = await backfill_feed_buttons(interaction.guild)
            await interaction.followup.send(
                f"✅ Backfilled ONR feed buttons!\n"
                f"- **{proposed_n}** proposed post(s) updated with `💬 Start Discussion`\n"
                f"- **{active_n}** active post(s) updated with `💬 Join Discussion`\n"
                f"- **{failed_n}** skipped/unreachable",
                ephemeral=True,
            )
        except Exception as e:
            await report_error(interaction, e, "Failed to backfill ONR discussion buttons")

    @app_commands.command(
        name="weekly-edition",
        description="Manually export this Tuesday's Top 5 cohort for social video rendering (Admin).",
    )
    @app_commands.describe(force="Overwrite this week's edition if it already exists (default: False)")
    @require_clearance("ec_admin", guild_only=True)
    async def weekly_edition(self, interaction: discord.Interaction, force: bool = False):
        try:
            await interaction.response.defer(ephemeral=True)
            edition = await ensure_tuesday_video_edition(interaction.guild, force=force)
            if edition is None:
                return await interaction.followup.send(
                    "ℹ️ This Tuesday's weekly edition is already queued. Pass `force:True` to re-export.",
                    ephemeral=True,
                )
            await interaction.followup.send(
                f"✅ Queued edition **`{edition.edition_id}`** (`{edition.overall_status}`, "
                f"{len(edition.featured_arxiv_ids)} paper(s)).\n"
                f"Export path: `{edition.top5_export_path}`\n"
                f"*`onm-content-ops` will automatically render and post it for review (or run `/onm-social render edition_id:{edition.edition_id}`).*",
                ephemeral=True,
            )
        except Exception as e:
            await report_error(interaction, e, "Failed to create weekly video edition")

    @app_commands.command(name="get", description="Test fetching and formatting a paper privately.")
    @app_commands.describe(arxiv_id="Specific arXiv ID (e.g. 2607.00286). Leave blank for latest matching query.")
    async def get_paper(self, interaction: discord.Interaction, arxiv_id: str = None):
        if arxiv_id and not ARXIV_ID_REGEX.match(arxiv_id):
            return await interaction.response.send_message("❌ Invalid ArXiv ID format.", ephemeral=True)

        await interaction.response.send_message("🔍 Fetching paper data from arXiv...", ephemeral=True)
        try:
            from services.arxiv import fetch_arxiv_feed, scrape_paper_license, verify_open_license
            if not arxiv_id:
                paper = None
                cached_latest = await asyncio.to_thread(cache_get, "latest_paper.json", "researchbot")
                if cached_latest:
                    try:
                        paper = ArxivPaper.model_validate_json(cached_latest.read_text(encoding="utf-8"))
                    except Exception:
                        paper = None
                if not paper:
                    papers = await fetch_and_filter_new_papers(
                        query=config.ARXIV_CURRENT_QUERY, max_results=15, skip_cached=False, save_to_cache=False
                    )
                    if not papers:
                        return await interaction.edit_original_response(content="❌ No open papers found matching the query.")
                    paper = papers[0]
                    await asyncio.to_thread(cache_put, "latest_paper.json", paper.model_dump_json(indent=2), "researchbot")
            else:
                paper = await onr_papers_store.get_async(arxiv_id)
                if not paper:
                    raw_papers = await fetch_arxiv_feed(id_list=arxiv_id)
                    if not raw_papers:
                        return await interaction.edit_original_response(content="❌ Paper not found on arXiv.")
                    raw = raw_papers[0]
                    scraped_id = raw["arxiv_id"]
                    license_uri = await scrape_paper_license(scraped_id)
                    is_open = verify_open_license(license_uri)
                    paper = ArxivPaper(
                        arxiv_id=scraped_id,
                        title=raw["title"],
                        summary=raw["summary"],
                        authors=raw["authors"],
                        published_date=raw["published_date"],
                        url=raw["url"],
                        pdf_url=raw["pdf_url"],
                        license=license_uri or "unknown",
                        is_open_license=is_open,
                        submitted_by="manual_get",
                    )

            if arxiv_id and not paper.is_open_license:
                from services.arxiv import format_license_uri
                return await interaction.edit_original_response(
                    content=f"{OPEN_ACCESS_POLICY_MSG}\n\n*Detected License:* `{format_license_uri(paper.license)}`"
                )

            discussion_chan = resolve_discussion_channel(interaction.guild)
            embed = build_paper_embed(paper, discussion_channel=discussion_chan, include_instructions=True)
            await interaction.edit_original_response(content="✅ **Paper formatting preview:**", embed=embed)
        except Exception as e:
            await report_error(interaction, e, "Failed to fetch paper for testing")

    @app_commands.command(name="debug", description="View the API query URL being used to poll arXiv and current store counts.")
    async def debug(self, interaction: discord.Interaction):
        try:
            encoded_query = urllib.parse.quote(config.ARXIV_CURRENT_QUERY)
            url = f"{config.ARXIV_BASE_URL}?search_query={encoded_query}&{config.ARXIV_CURRENT_FLAGS}&max_results=50"

            papers_count = await onr_papers_store.count_async()
            stats_count = await onr_stats_store.count_async()

            msg = (
                f"**ONR Listener Debug**\n**API Target URL:**\n`{url}`\n\n**Query Parameters:**\n"
                f"- `search_query`: `{config.ARXIV_CURRENT_QUERY}`\n- `flags`: `{config.ARXIV_CURRENT_FLAGS}`\n"
                f"- `max_results`: 50 (Polling)\n\n**SQLite Store State:**\n"
                f"- Processed Papers (Open & Closed): `{papers_count}`\n- Active/Historical State Trackers: `{stats_count}`\n\n"
                f"[Click here to view raw XML output]({url})"
            )
            await interaction.response.send_message(msg, ephemeral=True)
        except Exception as e:
            await report_error(interaction, e, "Failed to inspect ONR debug state")

    @app_commands.command(
        name="weekly-json",
        description="DM a debug JSON dump of the past week's top ONR papers for local dev/testing.",
    )
    @app_commands.describe(
        days="Lookback window in days (1-30, default: 7)",
        limit="Number of top-voted papers to include (1-25, default: 5)",
        recipient="Optional member to DM instead of yourself (requires admin/technical clearance)",
    )
    @app_commands.guild_only()
    async def weekly_json(
        self,
        interaction: discord.Interaction,
        days: app_commands.Range[int, 1, 30] = 7,
        limit: app_commands.Range[int, 1, 25] = 5,
        recipient: discord.Member | None = None,
    ):
        try:
            target_user = recipient or interaction.user
            if target_user.bot:
                return await interaction.response.send_message("❌ Cannot DM a bot user.", ephemeral=True)

            if target_user.id != interaction.user.id:
                is_authorized = _has_permission(interaction.user, "ec_admin") or _has_permission(
                    interaction.user, "volunteer_technical"
                )
                if not is_authorized:
                    return await interaction.response.send_message(
                        "❌ Unauthorized: You can only request this debug export for yourself.", ephemeral=True
                    )

            await interaction.response.defer(ephemeral=True)
            export_bundle = await build_weekly_top_papers_export(interaction.guild, days=days, limit=limit)

            date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            filename = f"onr_weekly_top{limit}_{date_tag}.json"
            json_file = text_to_file(export_bundle.model_dump_json(indent=2), filename)

            dm_msg = (
                f"🧪 **ONR Weekly Top {limit} Papers (Debug JSON Export)**\n"
                f"Window: Last **{days}** day(s) in `#{export_bundle.channel_name}`\n"
                f"Included: **{len(export_bundle.items)}** of **{export_bundle.total_candidates_in_window}** tracked paper(s)\n\n"
                f"*Note: This debug export is intended for local development and image/video template testing. "
                f"Unique 🔥 vote counts exclude the bot's placeholder reaction.*"
            )
            if not export_bundle.items:
                dm_msg += "\n\n⚠️ *No papers matched this lookback window; try increasing `days` for test fixtures.*"

            if target_user.id == interaction.user.id:
                await send_report(
                    interaction,
                    dm_msg,
                    file_to_send=json_file,
                    ephemeral_ack=f"✅ Debug JSON (`{filename}`) sent to your DMs!",
                )
            else:
                try:
                    await target_user.send(content=dm_msg, file=json_file)
                    await interaction.edit_original_response(
                        content=f"✅ Debug JSON (`{filename}`) sent via DM to {target_user.mention} ({len(export_bundle.items)} items)."
                    )
                except discord.Forbidden:
                    await interaction.edit_original_response(
                        content=f"❌ Could not DM {target_user.mention} (their DMs are closed)."
                    )
        except Exception as e:
            await report_error(interaction, e, "Failed to generate weekly debug JSON")

    @app_commands.command(name="submit", description="Manually submit an arXiv URL to the ONR Listener pipeline.")
    @app_commands.describe(arxiv_url="The full arXiv abstract URL")
    async def submit(self, interaction: discord.Interaction, arxiv_url: str):
        await interaction.response.send_message("🔍 Processing and checking license...", ephemeral=True)
        await self.process_manual_submission(interaction, arxiv_url)

    async def process_manual_submission(self, interaction: discord.Interaction, arxiv_url: str):
        try:
            _, msg, _ = await submit_arxiv_for_qa(interaction.guild, interaction.user, arxiv_url)
            await interaction.edit_original_response(content=msg)
        except Exception as e:
            logger.error(f"Failed to submit paper: {e}")
            await interaction.edit_original_response(content=f"❌ Failed to submit paper: {e}")

    @app_commands.command(name="report", description="Generate an engagement report for tracked ONR papers.")
    @app_commands.describe(days="How many days back to analyze")
    @require_clearance("ec_admin", guild_only=True)
    async def report(self, interaction: discord.Interaction, days: app_commands.Range[int, 1, 30] = 7):
        try:
            await interaction.response.send_message("📊 Compiling engagement report...", ephemeral=True)
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)

            all_states = await onr_stats_store.list_all_async()
            active_stats = []
            papers_dict = {}

            for state in all_states:
                if state.arxiv_id == "latest_paper":
                    continue
                dt_str = state.thread_created_at or state.proposed_at
                updated_dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))

                if updated_dt >= cutoff:
                    active_stats.append(state)
                    paper = await onr_papers_store.get_async(state.arxiv_id)
                    if paper:
                        papers_dict[state.arxiv_id] = paper

            report_str = generate_engagement_report(active_stats, papers_dict, days)
            report_file = text_to_file(report_str, f"onr_engagement_{days}d.md")

            await send_report(interaction, "📊 ONR Engagement Report generated:", file_to_send=report_file)
        except Exception as e:
            await report_error(interaction, e, "Failed to generate report")

    @app_commands.command(name="state-list", description="List all active ONR paper states (Admin).")
    @require_clearance("ec_admin", guild_only=True)
    async def state_list(self, interaction: discord.Interaction):
        try:
            active_states = await onr_stats_store.list_by_status_async(["submitted", "proposed", "active"])
            active_states = [s for s in active_states if s.arxiv_id != "latest_paper"]

            if not active_states:
                return await interaction.response.send_message("No active ONR states found.", ephemeral=True)

            lines = [f"**Active ONR Pipeline States ({len(active_states)}):**"]
            for s in sorted(active_states, key=lambda x: (x.status, x.arxiv_id)):
                lines.append(f"- `{s.arxiv_id}` | Status: **{s.status.upper()}** | 🔥 {s.thumbs_up} | 💬 {s.thread_messages}")

            body = "\n".join(lines)
            if len(body) <= 1950:
                await interaction.response.send_message(body, ephemeral=True)
            else:
                await interaction.response.send_message(
                    f"📋 Active ONR pipeline states ({len(active_states)} total) attached:",
                    file=text_to_file(body, "onr_active_states.md"),
                    ephemeral=True,
                )
        except Exception as e:
            await report_error(interaction, e, "Failed to list active ONR states")

    @app_commands.command(name="state-rm", description="Remove a paper from the state machine entirely (Admin).")
    @app_commands.describe(arxiv_id="The arXiv ID of the paper to remove")
    @require_clearance("ec_admin", guild_only=True)
    async def state_rm(self, interaction: discord.Interaction, arxiv_id: str):
        if not ARXIV_ID_REGEX.match(arxiv_id):
            return await interaction.response.send_message("❌ Invalid ArXiv ID format.", ephemeral=True)

        try:
            await onr_stats_store.delete_async(arxiv_id)
            await onr_papers_store.delete_async(arxiv_id)
            await interaction.response.send_message(f"✅ Removed state and cache for `{arxiv_id}`.", ephemeral=True)
        except Exception as e:
            await report_error(interaction, e, "Failed to remove state")


async def setup(bot: commands.Bot):
    await bot.add_cog(ONRResearchCog(bot))
