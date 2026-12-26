from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from datetime import datetime, time as dt_time, timezone
from pathlib import Path
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from models.onr import WeeklyTopPapersExport
from models.social import (
    PlatformPublishState,
    VideoRenderResult,
    WeeklyMissionBoardExport,
    WeeklyVideoEdition,
    compute_overall_status,
)
from pipeline.mission_board.weekly_digest import (
    ensure_weekly_mission_board_edition,
    get_mission_board_edition_bounds,
)
from pipeline.video.caption import (
    BLUESKY_THREAD_MAX_CHARS,
    LINKEDIN_MAX_CHARS,
    YOUTUBE_MAX_CHARS,
    build_caption_for_platform,
    build_youtube_comment_for_export,
)
from pipeline.video.formats import FORMATS
from pipeline.video.renderer import render_video_edition_async, resolve_music_credit
from pipeline.video.slides_common import fmt_window
from services.bluesky import is_bluesky_configured, parse_bluesky_thread, publish_bluesky_video_thread
from services.linkedin import is_linkedin_configured, publish_linkedin_video
from services.state_store import TypedStateStore
from services.youtube import (
    DEFAULT_SHORTS_TAGS,
    MISSION_BOARD_SHORTS_TAGS,
    apply_youtube_short_thumbnail,
    is_youtube_configured,
    parse_youtube_caption,
    post_youtube_comment,
    publish_youtube_short,
)
from utils.checks import has_any_clearance, require_any_clearance, resolve_member
from utils.discord_utils import report_error, resolve_text_channel

logger = logging.getLogger(__name__)

SOCIAL_ALLOWED_ROLES = ("ec_admin", "volunteer_content", "volunteer_technical")
MAX_DISCORD_VIDEO_BYTES = 19 * 1024 * 1024
MESSAGE_EDIT_TIMEOUT_SECONDS = 15.0
API_PUBLISH_TIMEOUT_SECONDS = 300.0
THUMBNAIL_APPLY_TIMEOUT_SECONDS = 150.0
COMMENT_POST_TIMEOUT_SECONDS = 30.0
social_editions_store = TypedStateStore(WeeklyVideoEdition, "social_editions")

_edition_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = WeakKeyDictionary()

PLATFORM_CHOICES = [
    app_commands.Choice(name="All Configured Platforms", value="all"),
    app_commands.Choice(name="LinkedIn (4:5)", value="linkedin"),
    app_commands.Choice(name="YouTube Shorts (9:16)", value="youtube"),
    app_commands.Choice(name="Bluesky (4:5 + Thread)", value="bluesky"),
]


def _platform_display(platform: str) -> str:
    return {
        "linkedin": "LinkedIn",
        "youtube": "YouTube Shorts",
        "bluesky": "Bluesky",
    }.get(platform, platform.title())


def _is_api_publish_ready(platform: str) -> bool:
    if platform == "linkedin":
        return is_linkedin_configured()
    if platform == "youtube":
        return is_youtube_configured()
    if platform == "bluesky":
        return is_bluesky_configured()
    return False


def _publishing_mode_label(platform: str) -> str:
    if platform == "linkedin" and is_linkedin_configured():
        return "LinkedIn API"
    if platform == "youtube" and is_youtube_configured():
        return f"YouTube API ({config.YOUTUBE_PRIVACY_STATUS})"
    if platform == "bluesky" and is_bluesky_configured():
        return f"Bluesky API (@{config.BLUESKY_HANDLE})"
    return "Manual Posting"


def _resolve_slide1_thumbnail(pstate: PlatformPublishState, platform: str) -> Path | None:
    """Locates slide 1 (00_intro.png) for a rendered platform edition."""
    candidates: list[Path] = []
    if pstate.stills_dir:
        candidates.append(Path(pstate.stills_dir))
    if pstate.rendered_mp4_path:
        candidates.append(Path(pstate.rendered_mp4_path).parent / f"stills_{platform}")

    for stills_dir in candidates:
        intro = stills_dir / "00_intro.png"
        if intro.is_file():
            return intro
        if stills_dir.is_dir():
            pngs = sorted(stills_dir.glob("*.png"))
            if pngs:
                return pngs[0]
    return None


def _is_mission_board(edition: WeeklyVideoEdition | None) -> bool:
    return bool(edition and edition.series == "mission_board")


def _series_label(edition: WeeklyVideoEdition | None) -> str:
    return "Mission Board" if _is_mission_board(edition) else "ONR"


def _fmt_mission_board_date(export: WeeklyMissionBoardExport | None) -> str:
    if not export:
        return ""
    ts = export.window.end_utc or export.generated_at
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return f"{dt:%b} {dt.day}, {dt:%Y}"
    except (ValueError, TypeError):
        return ""


def _build_video_alt_text(
    edition: WeeklyVideoEdition, export: WeeklyTopPapersExport | WeeklyMissionBoardExport | None
) -> str:
    if _is_mission_board(edition):
        if isinstance(export, WeeklyMissionBoardExport) and export.items:
            labels = "; ".join(f"#{it.rank} [{it.project_name}] {it.title}" for it in export.items[:5])
            return f"Open Neuromorphic Mission Board Featured Issues ({edition.edition_id}): {labels}"[:1000]
        return f"Open Neuromorphic Mission Board Featured Issues video ({edition.edition_id})"
    if isinstance(export, WeeklyTopPapersExport) and export.items:
        titles = "; ".join(f"#{it.rank} {it.title}" for it in export.items[:5])
        return f"Open Neuromorphic Weekly Top {len(export.items)} open-access neuromorphic papers ({edition.edition_id}): {titles}"[:1000]
    return f"Open Neuromorphic Weekly Top Papers video ({edition.edition_id})"


def _get_edition_lock(edition_id: str, platform: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per_loop = _edition_locks.get(loop)
    if per_loop is None:
        per_loop = {}
        _edition_locks[loop] = per_loop
    key = f"{edition_id}:{platform}"
    lock = per_loop.get(key)
    if lock is None:
        lock = asyncio.Lock()
        per_loop[key] = lock
    return lock


def _resolve_max_upload_bytes(channel: discord.abc.GuildChannel | None) -> int:
    guild = getattr(channel, "guild", None)
    raw_limit = getattr(guild, "filesize_limit", None)
    if isinstance(raw_limit, int) and raw_limit > 1_024 * 1_024:
        return max(1_024 * 1_024, raw_limit - 512 * 1_024)
    return MAX_DISCORD_VIDEO_BYTES


def _load_export_sync(
    path: Path, series: str | None = None
) -> WeeklyTopPapersExport | WeeklyMissionBoardExport:
    raw_text = path.read_text(encoding="utf-8")
    if series == "mission_board":
        return WeeklyMissionBoardExport.model_validate_json(raw_text)
    if series is None:
        try:
            payload = json.loads(raw_text)
            if isinstance(payload, dict) and payload.get("series") == "mission_board":
                return WeeklyMissionBoardExport.model_validate(payload)
        except json.JSONDecodeError:
            pass
    return WeeklyTopPapersExport.model_validate_json(raw_text)


async def _load_export_optional(
    edition: WeeklyVideoEdition,
) -> WeeklyTopPapersExport | WeeklyMissionBoardExport | None:
    exp_p = Path(edition.top5_export_path)
    if await asyncio.to_thread(exp_p.is_file):
        return await asyncio.to_thread(_load_export_sync, exp_p, edition.series)
    return None


def _audio_status_note(result: VideoRenderResult, prefix: str | None = None) -> str | None:
    if result.audio_track:
        audio_line = f"🎵 Audio: `{result.audio_track}`"
    else:
        audio_line = "⚠️ No MP3 found in `pipeline/video/assets/audio/` — rendered with silent audio."
    if prefix:
        return f"{prefix}\n{audio_line}"
    return audio_line


def _build_starter_content(
    edition: WeeklyVideoEdition,
    platform: str,
    export: WeeklyTopPapersExport | WeeklyMissionBoardExport | None = None,
    actor_mention: str | None = None,
) -> str:
    pstate = edition.platforms.get(platform) or PlatformPublishState()
    if isinstance(export, WeeklyMissionBoardExport):
        win_str = _fmt_mission_board_date(export)
    elif isinstance(export, WeeklyTopPapersExport):
        win_str = fmt_window(export.model_dump())
    else:
        win_str = ""
    win_part = f" ({win_str})" if win_str else ""
    if _is_mission_board(edition):
        item_count = len(edition.featured_item_ids)
        count_label = f"{item_count} issue(s)"
        header = f"🛠️ **Weekly Mission Board Video — `{edition.edition_id}`** ({_platform_display(platform)}{win_part})"
    else:
        item_count = len(edition.featured_arxiv_ids)
        count_label = f"{item_count} paper(s)"
        header = f"🎬 **Weekly ONR Video — `{edition.edition_id}`** ({_platform_display(platform)}{win_part})"

    if pstate.status == "published":
        who = f" by {actor_mention}" if actor_mention else ""
        link = f" · [View Post](<{pstate.external_post_url}>)" if pstate.external_post_url else ""
        return f"{header}\n✅ Status: `published`{who}{link}"
    if pstate.status == "rejected":
        who = f" by {actor_mention}" if actor_mention else ""
        return f"{header}\n❌ Status: `rejected`{who}"
    action_hint = "approve & publish" if _is_api_publish_ready(platform) else "mark posted"
    return (
        f"{header}\n"
        f"Status: `{pstate.status}` · {count_label} · Open thread to preview video, edit caption, or {action_hint}."
    )


async def _resolve_review_thread(channel: discord.TextChannel, thread_id: int | None):
    if not thread_id:
        return None
    guild = getattr(channel, "guild", None)
    if not guild:
        return None
    thread = guild.get_thread(thread_id) if hasattr(guild, "get_thread") else None
    if thread is None and hasattr(guild, "fetch_channel"):
        try:
            fetched = await guild.fetch_channel(thread_id)
            if hasattr(fetched, "send"):
                thread = fetched
        except Exception as e:
            logger.debug(f"Could not fetch review thread {thread_id}: {e}")
            return None
    if thread is not None and getattr(thread, "archived", False) and hasattr(thread, "edit"):
        try:
            await thread.edit(archived=False)
        except Exception as e:
            logger.debug(f"Could not unarchive review thread {thread_id}: {e}")
    return thread


async def _update_starter_message(
    guild: discord.Guild | None,
    edition: WeeklyVideoEdition,
    platform: str,
    export: WeeklyTopPapersExport | WeeklyMissionBoardExport | None = None,
    actor_mention: str | None = None,
    fallback_channel: discord.TextChannel | None = None,
) -> None:
    pstate = edition.platforms.get(platform)
    if not pstate or not pstate.review_starter_message_id:
        return
    parent_chan = fallback_channel or resolve_text_channel(guild, config.SOCIAL_MEDIA_CHANNEL)
    if not parent_chan or not hasattr(parent_chan, "fetch_message"):
        return
    try:
        starter_msg = await asyncio.wait_for(
            parent_chan.fetch_message(pstate.review_starter_message_id),
            timeout=MESSAGE_EDIT_TIMEOUT_SECONDS,
        )
        await asyncio.wait_for(
            starter_msg.edit(
                content=_build_starter_content(edition, platform, export=export, actor_mention=actor_mention)
            ),
            timeout=MESSAGE_EDIT_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.debug(f"Could not update review starter message {pstate.review_starter_message_id}: {e}")


async def render_edition_platform(
    edition_id: str,
    platform: str = "linkedin",
    keep_existing_caption: bool = False,
) -> tuple[WeeklyVideoEdition, VideoRenderResult, WeeklyTopPapersExport | WeeklyMissionBoardExport]:
    if platform not in FORMATS:
        raise ValueError(f"Unsupported video platform `{platform}`.")
    edition = await social_editions_store.get_async(edition_id)
    if not edition:
        raise ValueError(f"Edition `{edition_id}` not found in state store.")

    export_path = Path(edition.top5_export_path)
    if not await asyncio.to_thread(export_path.is_file):
        raise FileNotFoundError(f"Export JSON not found at `{export_path}`.")

    export = await asyncio.to_thread(_load_export_sync, export_path, edition.series)
    out_dir = Path(config.SOCIAL_VIDEOS_DIR) / edition_id
    out_mp4 = out_dir / f"{edition_id}_{platform}.mp4"
    stills_dir = out_dir / f"stills_{platform}"

    result = await render_video_edition_async(
        data=export.model_dump(),
        out_mp4=out_mp4,
        stills_dir=stills_dir,
        target=platform,
        series=edition.series,
        audio_seed=edition_id,
    )

    prev = edition.platforms.get(platform)
    if keep_existing_caption and prev and prev.caption_text:
        caption = prev.caption_text
    else:
        music_credit = (
            resolve_music_credit(result.audio_track, series=edition.series)
            if result.audio_track
            else ""
        )
        caption = build_caption_for_platform(platform, export, music_credit=music_credit)

    now_iso = datetime.now(timezone.utc).isoformat()
    edition.platforms[platform] = PlatformPublishState(
        status="rendered",
        rendered_mp4_path=str(result.out_mp4),
        stills_dir=str(result.stills_dir) if result.stills_dir else None,
        caption_text=caption,
        review_message_id=prev.review_message_id if prev else None,
        review_thread_id=prev.review_thread_id if prev else None,
        review_starter_message_id=prev.review_starter_message_id if prev else None,
        rendered_at=now_iso,
        error_message=None,
    )
    edition.overall_status = compute_overall_status(edition.platforms)
    await social_editions_store.put_async(edition_id, edition)
    return edition, result, export


def build_review_embed(
    edition: WeeklyVideoEdition,
    platform: str,
    export: WeeklyTopPapersExport | WeeklyMissionBoardExport | None = None,
    status_note: str | None = None,
) -> discord.Embed:
    pstate = edition.platforms.get(platform) or PlatformPublishState()
    color_map = {
        "pending_approval": discord.Color.gold(),
        "rendered": discord.Color.blue(),
        "published": discord.Color.green(),
        "rejected": discord.Color.dark_grey(),
        "failed": discord.Color.red(),
    }
    if _is_mission_board(edition):
        title_str = f"🛠️ Mission Board Weekly Video Review — {edition.edition_id} ({_platform_display(platform)})"
    else:
        title_str = f"🎬 ONR Weekly Video Review — {edition.edition_id} ({_platform_display(platform)})"
    embed = discord.Embed(
        title=title_str,
        color=color_map.get(pstate.status, discord.Color.blurple()),
    )

    if isinstance(export, WeeklyMissionBoardExport):
        win_str = _fmt_mission_board_date(export)
        win_label = "Snapshot Date"
    elif isinstance(export, WeeklyTopPapersExport):
        win_str = fmt_window(export.model_dump())
        win_label = "Cohort Window"
    else:
        win_str = ""
        win_label = "Cohort Window"
    meta_lines = [f"**Status:** `{pstate.status}`"]
    if win_str:
        meta_lines.append(f"**{win_label}:** {win_str}")
    if pstate.rendered_mp4_path:
        mp4 = Path(pstate.rendered_mp4_path)
        size_mb = (mp4.stat().st_size / (1024 * 1024)) if mp4.is_file() else 0.0
        meta_lines.append(f"**Video:** `{mp4.name}` ({size_mb:.2f} MB)")
    meta_lines.append(f"**Publishing:** {_publishing_mode_label(platform)}")
    if pstate.external_post_url:
        meta_lines.append(f"**Live Post:** {pstate.external_post_url}")
    if status_note:
        meta_lines.append(f"\n{status_note}")

    header = "\n".join(meta_lines)
    caption = (pstate.caption_text or "").strip()
    if caption:
        cap_heading = {
            "youtube": "Title & Description",
            "bluesky": "Bluesky Thread (separated by ---)",
        }.get(platform, "Post Caption")
        prefix = f"{header}\n\n**{cap_heading}**\n```text\n"
        suffix = "\n```"
        max_cap = max(0, 4096 - len(prefix) - len(suffix))
        safe_caption = caption.replace("```", "``\u200b`")
        if len(safe_caption) > max_cap:
            safe_caption = safe_caption[: max(0, max_cap - 1)].rstrip() + "…"
        embed.description = f"{prefix}{safe_caption}{suffix}"
    else:
        embed.description = header

    embed.set_footer(text=f"Edition: {edition.edition_id} | Platform: {platform}")
    return embed


class SocialReviewButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"sp:(?P<act>approve|edit|rerender|reject):(?P<ed>[a-z0-9-]+):(?P<plat>[a-z0-9_]+)",
):
    def __init__(
        self,
        action: str,
        edition_id: str,
        platform: str,
        label: str,
        style: discord.ButtonStyle,
        disabled: bool = False,
    ):
        self.action = action
        self.edition_id = edition_id
        self.platform = platform
        custom_id = f"sp:{action}:{edition_id}:{platform}"
        super().__init__(
            discord.ui.Button(label=label, style=style, custom_id=custom_id[:100], disabled=disabled)
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item, match: re.Match[str]):
        return cls(
            action=match.group("act"),
            edition_id=match.group("ed"),
            platform=match.group("plat"),
            label=item.label or "",
            style=item.style,
            disabled=item.disabled,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not has_any_clearance(resolve_member(interaction), *SOCIAL_ALLOWED_ROLES):
            await interaction.response.send_message(
                "❌ Unauthorized: Social publishing review requires `ec_admin`, `volunteer_content`, or `volunteer_technical` role.",
                ephemeral=True,
            )
            return False
        return True

    async def callback(self, interaction: discord.Interaction):
        lock = _get_edition_lock(self.edition_id, self.platform)
        if lock.locked():
            return await interaction.response.send_message(
                f"⏳ An operation is already in progress for `{self.edition_id}` ({self.platform}). Please wait a moment.",
                ephemeral=True,
            )

        if self.action == "edit":
            edition = await social_editions_store.get_async(self.edition_id)
            if not edition or self.platform not in edition.platforms:
                return await interaction.response.send_message(
                    f"❌ Edition `{self.edition_id}` ({self.platform}) not found.", ephemeral=True
                )
            pstate = edition.platforms[self.platform]
            if pstate.status == "published":
                return await interaction.response.send_message(
                    "⚠️ This edition has already been published and cannot be edited.", ephemeral=True
                )
            await interaction.response.send_modal(
                EditCaptionModal(self.edition_id, self.platform, pstate.caption_text or "", interaction.message)
            )
            return

        if self.action == "approve" and not _is_api_publish_ready(self.platform):
            edition = await social_editions_store.get_async(self.edition_id)
            if not edition or self.platform not in edition.platforms:
                return await interaction.response.send_message(
                    f"❌ Edition `{self.edition_id}` ({self.platform}) not found.", ephemeral=True
                )
            pstate = edition.platforms[self.platform]
            if pstate.status == "published":
                return await interaction.response.send_message(
                    f"⚠️ Edition `{self.edition_id}` ({self.platform}) is already marked as posted.", ephemeral=True
                )
            await interaction.response.send_modal(
                MarkPostedModal(self.edition_id, self.platform, interaction.message)
            )
            return

        # Type 6 silent component defer for approve allows public success followup AND ephemeral error followups.
        if self.action == "approve":
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True)

        async with lock:
            edition = await social_editions_store.get_async(self.edition_id)
            if not edition or self.platform not in edition.platforms:
                return await interaction.followup.send(
                    f"❌ Edition `{self.edition_id}` ({self.platform}) not found.", ephemeral=True
                )

            if self.action == "approve":
                await _handle_approve(interaction, edition, self.platform)
            elif self.action == "rerender":
                await _handle_rerender(interaction, edition, self.platform)
            elif self.action == "reject":
                await _handle_reject(interaction, edition, self.platform)


def build_review_view(edition_id: str, platform: str, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    approve_label = "✅ Approve & Publish" if _is_api_publish_ready(platform) else "✅ Mark Posted"
    view.add_item(SocialReviewButton("approve", edition_id, platform, approve_label, discord.ButtonStyle.success, disabled).item)
    view.add_item(SocialReviewButton("edit", edition_id, platform, "✏️ Edit Caption", discord.ButtonStyle.primary, disabled).item)
    view.add_item(SocialReviewButton("rerender", edition_id, platform, "🔄 Re-render", discord.ButtonStyle.secondary, disabled).item)
    view.add_item(SocialReviewButton("reject", edition_id, platform, "❌ Reject", discord.ButtonStyle.danger, disabled).item)
    return view


class EditCaptionModal(discord.ui.Modal, title="Edit Social Post Caption"):
    caption_input = discord.ui.TextInput(
        label="Post Caption",
        style=discord.TextStyle.paragraph,
        max_length=YOUTUBE_MAX_CHARS,
        required=True,
    )

    def __init__(self, edition_id: str, platform: str, current_caption: str, source_message: discord.Message | None):
        super().__init__()
        self.edition_id = edition_id
        self.platform = platform
        self.source_message = source_message
        if platform == "linkedin":
            max_chars = LINKEDIN_MAX_CHARS
        elif platform == "bluesky":
            max_chars = BLUESKY_THREAD_MAX_CHARS
        else:
            max_chars = YOUTUBE_MAX_CHARS
        self.caption_input.label = f"Post Caption (max {max_chars} chars)"
        self.caption_input.max_length = max_chars
        self.caption_input.default = current_caption[:max_chars]

    async def on_submit(self, interaction: discord.Interaction):
        lock = _get_edition_lock(self.edition_id, self.platform)
        if lock.locked():
            return await interaction.response.send_message(
                f"⏳ Edition `{self.edition_id}` ({self.platform}) is currently busy. Try again shortly.",
                ephemeral=True,
            )

        await interaction.response.defer(ephemeral=True)

        async with lock:
            edition = await social_editions_store.get_async(self.edition_id)
            if not edition or self.platform not in edition.platforms:
                return await interaction.followup.send("❌ Edition no longer exists.", ephemeral=True)
            pstate = edition.platforms[self.platform]
            if pstate.status == "published":
                return await interaction.followup.send("⚠️ Already published.", ephemeral=True)

            pstate.caption_text = (self.caption_input.value or "").strip()
            await social_editions_store.put_async(self.edition_id, edition)
            export = await _load_export_optional(edition)

            if self.source_message:
                try:
                    embed = build_review_embed(
                        edition,
                        self.platform,
                        export=export,
                        status_note=f"✏️ Caption edited by {interaction.user.mention}.",
                    )
                    await asyncio.wait_for(
                        self.source_message.edit(embed=embed),
                        timeout=MESSAGE_EDIT_TIMEOUT_SECONDS,
                    )
                except Exception as e:
                    logger.debug(f"Could not edit review message after caption edit: {e}")

            await interaction.followup.send(
                f"✅ Updated `{self.platform}` caption for edition `{self.edition_id}` ({len(pstate.caption_text)} chars).",
                ephemeral=True,
            )


class MarkPostedModal(discord.ui.Modal, title="Mark Video as Manually Posted"):
    post_url_input = discord.ui.TextInput(
        label="Live Post URL (optional)",
        placeholder="https://bsky.app/profile/... or https://youtube.com/shorts/...",
        max_length=300,
        required=False,
    )

    def __init__(self, edition_id: str, platform: str, source_message: discord.Message | None):
        super().__init__()
        self.edition_id = edition_id
        self.platform = platform
        self.source_message = source_message

    async def on_submit(self, interaction: discord.Interaction):
        raw_url = (self.post_url_input.value or "").strip()
        if raw_url and not raw_url.startswith(("http://", "https://")):
            return await interaction.response.send_message(
                "❌ Live Post URL must start with `http://` or `https://` (or leave blank).", ephemeral=True
            )

        lock = _get_edition_lock(self.edition_id, self.platform)
        if lock.locked():
            return await interaction.response.send_message(
                f"⏳ Edition `{self.edition_id}` ({self.platform}) is currently busy. Try again shortly.",
                ephemeral=True,
            )

        await interaction.response.defer()

        async with lock:
            edition = await social_editions_store.get_async(self.edition_id)
            if not edition or self.platform not in edition.platforms:
                return await interaction.followup.send("❌ Edition no longer exists.", ephemeral=True)
            pstate = edition.platforms[self.platform]
            if pstate.status == "published":
                return await interaction.followup.send("⚠️ Already marked as posted.", ephemeral=True)

            pstate.status = "published"
            pstate.published_at = datetime.now(timezone.utc).isoformat()
            pstate.external_post_url = raw_url or None
            pstate.error_message = None
            edition.overall_status = compute_overall_status(edition.platforms)
            await social_editions_store.put_async(self.edition_id, edition)

            export = await _load_export_optional(edition)
            if self.source_message:
                try:
                    embed = build_review_embed(
                        edition,
                        self.platform,
                        export=export,
                        status_note=f"✅ Marked as manually posted by {interaction.user.mention}.",
                    )
                    await asyncio.wait_for(
                        self.source_message.edit(
                            embed=embed, view=build_review_view(self.edition_id, self.platform, disabled=True)
                        ),
                        timeout=MESSAGE_EDIT_TIMEOUT_SECONDS,
                    )
                except Exception as e:
                    logger.debug(f"Could not edit review message after marking posted: {e}")

            await _update_starter_message(
                interaction.guild, edition, self.platform, export=export, actor_mention=interaction.user.mention
            )
            url_line = f"\n{raw_url}" if raw_url else ""
            await interaction.followup.send(
                f"✅ **Edition `{self.edition_id}` ({_platform_display(self.platform)}) marked as posted** by {interaction.user.mention}!{url_line}",
                ephemeral=False,
            )


async def _handle_approve(interaction: discord.Interaction, edition: WeeklyVideoEdition, platform: str) -> None:
    pstate = edition.platforms[platform]
    if pstate.status == "published":
        await interaction.followup.send(
            f"⚠️ Edition `{edition.edition_id}` ({platform}) is already published: {pstate.external_post_url or ''}",
            ephemeral=True,
        )
        return

    if not pstate.rendered_mp4_path or not await asyncio.to_thread(Path(pstate.rendered_mp4_path).is_file):
        await interaction.followup.send("❌ Rendered MP4 file is missing on disk. Click **🔄 Re-render** first.", ephemeral=True)
        return

    try:
        export = await _load_export_optional(edition)
        extra_notes: list[str] = []

        if platform == "linkedin":
            title = (
                f"Open Neuromorphic Ecosystem Pulse ({edition.edition_id})"
                if _is_mission_board(edition)
                else f"Open Neuromorphic Weekly Top Papers ({edition.edition_id})"
            )
            asset_id, _, post_url = await asyncio.wait_for(
                publish_linkedin_video(
                    mp4_path=Path(pstate.rendered_mp4_path),
                    commentary=pstate.caption_text or title,
                    title=title,
                ),
                timeout=API_PUBLISH_TIMEOUT_SECONDS,
            )
        elif platform == "youtube":
            fallback_title = (
                f"Active Open-Source Neuromorphic Issues ({edition.edition_id}) | ONM #Shorts"
                if _is_mission_board(edition)
                else f"Top Neuromorphic Papers ({edition.edition_id}) | Open Neuromorphic #Shorts"
            )
            yt_tags = MISSION_BOARD_SHORTS_TAGS if _is_mission_board(edition) else DEFAULT_SHORTS_TAGS
            yt_title, yt_desc = parse_youtube_caption(pstate.caption_text or "", fallback_title=fallback_title)
            asset_id, post_url = await asyncio.wait_for(
                publish_youtube_short(
                    mp4_path=Path(pstate.rendered_mp4_path),
                    title=yt_title,
                    description=yt_desc,
                    tags=yt_tags,
                ),
                timeout=API_PUBLISH_TIMEOUT_SECONDS,
            )
        elif platform == "bluesky":
            posts = parse_bluesky_thread(pstate.caption_text or "")
            if not posts:
                posts = [
                    f"Open Neuromorphic Ecosystem Pulse ({edition.edition_id})"
                    if _is_mission_board(edition)
                    else f"Open Neuromorphic Weekly Top Papers ({edition.edition_id})"
                ]
            alt_text = _build_video_alt_text(edition, export)
            asset_id, post_url, posted_count = await asyncio.wait_for(
                publish_bluesky_video_thread(
                    mp4_path=Path(pstate.rendered_mp4_path),
                    posts=posts,
                    alt_text=alt_text,
                    aspect_width=FORMATS["bluesky"].WIDTH,
                    aspect_height=FORMATS["bluesky"].HEIGHT,
                ),
                timeout=API_PUBLISH_TIMEOUT_SECONDS,
            )
            extra_notes.append(f"🧵 Published Bluesky thread ({posted_count}/{len(posts)} post(s)).")
        else:
            raise ValueError(f"Automated API publishing is not implemented for `{platform}`.")

        # Persist published state immediately before optional post-publish steps so retries never double-upload.
        pstate.status = "published"
        pstate.external_asset_urn = asset_id
        pstate.external_post_url = post_url
        pstate.published_at = datetime.now(timezone.utc).isoformat()
        pstate.error_message = None
        edition.overall_status = compute_overall_status(edition.platforms)
        await social_editions_store.put_async(edition.edition_id, edition)

        if platform == "youtube":
            thumb_path = await asyncio.to_thread(_resolve_slide1_thumbnail, pstate, platform)
            if thumb_path:
                try:
                    ok, thumb_msg = await asyncio.wait_for(
                        apply_youtube_short_thumbnail(asset_id, thumb_path),
                        timeout=THUMBNAIL_APPLY_TIMEOUT_SECONDS,
                    )
                    extra_notes.append(f"🖼️ {thumb_msg}" if ok else f"⚠️ {thumb_msg}")
                except Exception as thumb_err:
                    logger.warning(f"Thumbnail application failed for YouTube Short {asset_id}: {thumb_err}")
                    extra_notes.append(f"⚠️ Video published, but custom thumbnail failed: `{thumb_err}`")

            try:
                comment_body = build_youtube_comment_for_export(export)
                c_ok, c_msg = await asyncio.wait_for(
                    post_youtube_comment(asset_id, comment_body),
                    timeout=COMMENT_POST_TIMEOUT_SECONDS,
                )
                extra_notes.append(f"💬 {c_msg}" if c_ok else f"⚠️ {c_msg}")
            except Exception as comm_err:
                logger.warning(f"Auto-comment failed for YouTube Short {asset_id}: {comm_err}")
                extra_notes.append(f"⚠️ Video published, but comment failed: `{comm_err}`")

        status_note = f"✅ Approved & published by {interaction.user.mention}."
        if extra_notes:
            status_note = "\n".join([status_note, *extra_notes])

        if interaction.message:
            try:
                embed = build_review_embed(edition, platform, export=export, status_note=status_note)
                await asyncio.wait_for(
                    interaction.message.edit(embed=embed, view=build_review_view(edition.edition_id, platform, disabled=True)),
                    timeout=MESSAGE_EDIT_TIMEOUT_SECONDS,
                )
            except Exception as edit_err:
                logger.debug(f"Could not edit review message after publish: {edit_err}")

        await _update_starter_message(
            interaction.guild, edition, platform, export=export, actor_mention=interaction.user.mention
        )
        followup_msg = (
            f"🎉 **Published edition `{edition.edition_id}` to {_platform_display(platform)}!** "
            f"(approved by {interaction.user.mention})\n{post_url}"
        )
        if extra_notes:
            followup_msg += "\n" + "\n".join(extra_notes)
        await interaction.followup.send(followup_msg, ephemeral=False)
    except Exception as e:
        logger.exception(f"Failed publishing {edition.edition_id} ({platform}): {e}")
        pstate.error_message = str(e)
        await social_editions_store.put_async(edition.edition_id, edition)
        await interaction.followup.send(f"❌ Publish failed (state kept pending so you can retry): `{e}`", ephemeral=True)


async def _handle_rerender(interaction: discord.Interaction, edition: WeeklyVideoEdition, platform: str) -> None:
    pstate = edition.platforms[platform]
    if pstate.status == "published":
        await interaction.followup.send("⚠️ Already published; cannot re-render.", ephemeral=True)
        return
    try:
        updated_ed, result, export = await render_edition_platform(
            edition.edition_id, platform=platform, keep_existing_caption=True
        )
        chan = resolve_text_channel(interaction.guild, config.SOCIAL_MEDIA_CHANNEL)
        if chan:
            sent_msg = await post_review_card(
                chan,
                updated_ed,
                platform,
                export=export,
                status_note=_audio_status_note(result, f"🔄 Re-rendered by {interaction.user.mention}."),
            )
            dest_id = getattr(getattr(sent_msg, "channel", None), "id", None) or updated_ed.platforms[platform].review_thread_id or chan.id
            await interaction.followup.send(
                f"✅ Re-rendered `{edition.edition_id}` ({platform}) and posted fresh preview in <#{dest_id}>.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(f"✅ Re-rendered `{edition.edition_id}` ({platform}) (review channel not found).", ephemeral=True)
    except Exception as e:
        logger.exception(f"Re-render failed for {edition.edition_id} ({platform}): {e}")
        await interaction.followup.send(f"❌ Re-render failed: `{e}`", ephemeral=True)


async def _handle_reject(interaction: discord.Interaction, edition: WeeklyVideoEdition, platform: str) -> None:
    pstate = edition.platforms[platform]
    if pstate.status == "published":
        await interaction.followup.send("⚠️ Already published; cannot reject.", ephemeral=True)
        return

    pstate.status = "rejected"
    edition.overall_status = compute_overall_status(edition.platforms)
    await social_editions_store.put_async(edition.edition_id, edition)

    export = await _load_export_optional(edition)
    if interaction.message:
        try:
            embed = build_review_embed(
                edition, platform, export=export, status_note=f"❌ Rejected / skipped by {interaction.user.mention}."
            )
            await asyncio.wait_for(
                interaction.message.edit(embed=embed, view=build_review_view(edition.edition_id, platform, disabled=True)),
                timeout=MESSAGE_EDIT_TIMEOUT_SECONDS,
            )
        except Exception as edit_err:
            logger.debug(f"Could not edit review message after reject: {edit_err}")

    await _update_starter_message(
        interaction.guild, edition, platform, export=export, actor_mention=interaction.user.mention
    )
    await interaction.followup.send(f"🗑️ Marked edition `{edition.edition_id}` ({platform}) as rejected.", ephemeral=True)


async def post_review_card(
    channel: discord.TextChannel,
    edition: WeeklyVideoEdition,
    platform: str = "linkedin",
    export: WeeklyTopPapersExport | WeeklyMissionBoardExport | None = None,
    status_note: str | None = None,
) -> discord.Message:
    pstate = edition.platforms[platform]
    thread = await _resolve_review_thread(channel, pstate.review_thread_id)

    prev_msg_id = pstate.review_message_id
    if prev_msg_id:
        for container in (thread, channel):
            if container is None or not hasattr(container, "fetch_message"):
                continue
            try:
                old_msg = await container.fetch_message(prev_msg_id)
                await old_msg.edit(view=build_review_view(edition.edition_id, platform, disabled=True))
                break
            except Exception as e:
                logger.debug(f"Could not disable superseded review card {prev_msg_id}: {e}")

    pstate.status = "pending_approval"
    edition.overall_status = compute_overall_status(edition.platforms)
    await social_editions_store.put_async(edition.edition_id, edition)

    if thread is None:
        starter_msg = await channel.send(
            content=_build_starter_content(edition, platform, export=export)
        )
        if isinstance(getattr(starter_msg, "id", None), int):
            pstate.review_starter_message_id = starter_msg.id
        try:
            prefix = "Mission Board Video" if _is_mission_board(edition) else "Weekly Video"
            thread_name = f"{prefix} {edition.edition_id} ({_platform_display(platform)})"[:100]
            thread = await starter_msg.create_thread(name=thread_name, auto_archive_duration=10080)
            if isinstance(getattr(thread, "id", None), int):
                pstate.review_thread_id = thread.id
        except Exception as e:
            logger.warning(f"Could not create review thread in #{getattr(channel, 'name', channel.id)}: {e}")
            thread = None
    else:
        await _update_starter_message(
            getattr(channel, "guild", None), edition, platform, export=export, fallback_channel=channel
        )

    files: list[discord.File] = []
    extra_note = status_note or ""
    max_bytes = _resolve_max_upload_bytes(channel)

    if pstate.rendered_mp4_path:
        mp4_path = Path(pstate.rendered_mp4_path)
        if await asyncio.to_thread(mp4_path.is_file):
            mp4_bytes = await asyncio.to_thread(mp4_path.read_bytes)
            if len(mp4_bytes) <= max_bytes:
                files.append(discord.File(io.BytesIO(mp4_bytes), filename=mp4_path.name))
            else:
                extra_note = (extra_note + f"\n⚠️ Video exceeds Discord upload limit; stored on host at `{mp4_path}`.").strip()

    embed = build_review_embed(edition, platform, export=export, status_note=extra_note or None)
    view = build_review_view(edition.edition_id, platform, disabled=False)
    target_dest = thread or channel
    review_heading = (
        f"🛠️ **Weekly Mission Board {_platform_display(platform)} Review**"
        if _is_mission_board(edition)
        else f"📣 **Weekly ONR {_platform_display(platform)} Review**"
    )
    sent_msg = await target_dest.send(
        content=review_heading,
        embed=embed,
        files=files,
        view=view,
    )
    if isinstance(getattr(sent_msg, "id", None), int):
        pstate.review_message_id = sent_msg.id
    await social_editions_store.put_async(edition.edition_id, edition)
    return sent_msg


class SocialPublishingCog(commands.GroupCog, group_name="onm-social", group_description="Weekly Social Video & Publishing"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.bot.add_dynamic_items(SocialReviewButton)
        logger.info("SocialPublishingCog loaded.")

    async def cog_load(self):
        self.poll_pending_editions_task.start()

    def cog_unload(self):
        self.poll_pending_editions_task.cancel()

    async def process_pending_editions(self) -> int:
        guild = self.bot.get_guild(config.DISCORD_GUILD_ID)
        if not guild:
            return 0
        review_chan = resolve_text_channel(guild, config.SOCIAL_MEDIA_CHANNEL)
        if not review_chan:
            logger.warning(f"Social review channel '{config.SOCIAL_MEDIA_CHANNEL}' not found.")
            return 0

        editions = await social_editions_store.list_all_async()
        processed = 0
        for ed in sorted(editions, key=lambda e: e.edition_id):
            pending_plats = [
                plat for plat in sorted(ed.platforms.keys())
                if ed.platforms[plat].status == "pending_render"
            ]
            if not pending_plats:
                continue

            for plat in pending_plats:
                lock = _get_edition_lock(ed.edition_id, plat)
                if lock.locked():
                    continue
                async with lock:
                    fresh = await social_editions_store.get_async(ed.edition_id)
                    if not fresh:
                        continue
                    fresh_p = fresh.platforms.get(plat)
                    if not fresh_p or fresh_p.status != "pending_render":
                        continue
                    try:
                        updated_ed, result, export = await render_edition_platform(fresh.edition_id, platform=plat)
                        await post_review_card(
                            review_chan,
                            updated_ed,
                            platform=plat,
                            export=export,
                            status_note=_audio_status_note(result),
                        )
                        processed += 1
                    except Exception as e:
                        logger.exception(f"Failed rendering pending edition {fresh.edition_id} ({plat}): {e}")
                        pstate = fresh.platforms.setdefault(plat, PlatformPublishState())
                        pstate.status = "failed"
                        pstate.error_message = str(e)
                        fresh.overall_status = compute_overall_status(fresh.platforms)
                        await social_editions_store.put_async(fresh.edition_id, fresh)
                        try:
                            await review_chan.send(
                                f"⚠️ Failed to render weekly social video `{fresh.edition_id}` ({plat}): `{e}`\n"
                                f"Fix the issue and run `/onm-social render edition_id:{fresh.edition_id} platform:{plat}`."
                            )
                        except Exception:
                            pass
        return processed

    async def _maybe_queue_mission_board_edition(
        self, now: datetime | None = None
    ) -> WeeklyVideoEdition | None:
        tz = ZoneInfo(config.MISSION_BOARD_SCHEDULE_TIMEZONE)
        local_now = now.astimezone(tz) if now else datetime.now(tz)
        target_wd = int(config.MISSION_BOARD_SCHEDULE_WEEKDAY) % 7
        allowed_wds = (target_wd, (target_wd + 1) % 7, (target_wd + 2) % 7)
        if local_now.weekday() not in allowed_wds:
            return None

        hour_str, minute_str = config.MISSION_BOARD_SCHEDULE_TIME.split(":")
        sched_tod = dt_time(hour=int(hour_str), minute=int(minute_str))
        if local_now.weekday() == target_wd and local_now.time() < sched_tod:
            return None

        _, _, edition_id = get_mission_board_edition_bounds(reference_dt=local_now)
        existing = await social_editions_store.get_async(edition_id)
        if existing is not None:
            return None

        try:
            if local_now.weekday() != target_wd:
                logger.info(
                    f"Mission Board edition {edition_id} missing on weekday={local_now.weekday()}; running catch-up scan."
                )
            return await ensure_weekly_mission_board_edition(now=local_now)
        except Exception as e:
            logger.exception(f"Failed to queue weekly Mission Board edition: {e}")
            return None

    @tasks.loop(minutes=15)
    async def poll_pending_editions_task(self):
        await self.bot.wait_until_ready()
        try:
            await self._maybe_queue_mission_board_edition()
            await self.process_pending_editions()
        except Exception as e:
            logger.exception(f"Unhandled error in poll_pending_editions_task: {e}")

    @app_commands.command(name="status", description="List recent weekly social video editions and statuses.")
    @require_any_clearance(*SOCIAL_ALLOWED_ROLES, guild_only=True)
    async def social_status(self, interaction: discord.Interaction):
        try:
            editions = await social_editions_store.list_all_async()
            if not editions:
                return await interaction.response.send_message("No weekly social editions recorded yet.", ephemeral=True)

            lines = ["**Recent Weekly Social Editions:**"]
            for ed in sorted(editions, key=lambda e: e.edition_id, reverse=True)[:10]:
                if ed.platforms:
                    plat_parts = []
                    for pname, pst in sorted(ed.platforms.items()):
                        url_str = f" ([Post](<{pst.external_post_url}>))" if pst.external_post_url else ""
                        plat_parts.append(f"{_platform_display(pname)}: `{pst.status}`{url_str}")
                    plat_summary = " | ".join(plat_parts)
                else:
                    plat_summary = "none"
                if _is_mission_board(ed):
                    count_str = f"Issues: {len(ed.featured_item_ids)}"
                else:
                    count_str = f"Papers: {len(ed.featured_arxiv_ids)}"
                lines.append(
                    f"- `{ed.edition_id}` ({_series_label(ed)}) | Overall: **{ed.overall_status}** | {plat_summary} | {count_str}"
                )
            await interaction.response.send_message("\n".join(lines), ephemeral=True)
        except Exception as e:
            await report_error(interaction, e, "Failed to list social editions")

    @app_commands.command(
        name="mission-board",
        description="Scan Collaboration Network & Mission Board issues and queue this week's short.",
    )
    @app_commands.describe(
        force="Overwrite this week's Mission Board edition if it already exists (default: False)",
        render_now="Immediately render videos and post review cards (default: True)",
    )
    @require_any_clearance(*SOCIAL_ALLOWED_ROLES, guild_only=True)
    async def social_mission_board(
        self,
        interaction: discord.Interaction,
        force: bool = False,
        render_now: bool = True,
    ):
        try:
            await interaction.response.defer(ephemeral=True)
            edition = await ensure_weekly_mission_board_edition(force=force)
            if edition is None:
                return await interaction.followup.send(
                    "ℹ️ This week's Mission Board edition is already queued. Pass `force:True` to re-scan.",
                    ephemeral=True,
                )
            summary_lines = [
                f"✅ Queued Mission Board edition **`{edition.edition_id}`** (`{edition.overall_status}`, "
                f"{len(edition.featured_item_ids)} issue(s))."
            ]
            if render_now and edition.platforms:
                chan = resolve_text_channel(interaction.guild, config.SOCIAL_MEDIA_CHANNEL)
                for plat in list(edition.platforms.keys()):
                    lock = _get_edition_lock(edition.edition_id, plat)
                    async with lock:
                        updated_ed, result, export = await render_edition_platform(
                            edition.edition_id, platform=plat
                        )
                        if chan:
                            sent_msg = await post_review_card(
                                chan,
                                updated_ed,
                                platform=plat,
                                export=export,
                                status_note=_audio_status_note(result),
                            )
                            dest_id = (
                                getattr(getattr(sent_msg, "channel", None), "id", None)
                                or updated_ed.platforms[plat].review_thread_id
                                or chan.id
                            )
                            summary_lines.append(
                                f"🎬 `{plat}`: rendered `{result.out_mp4.name}` ({result.duration_seconds:.1f}s) → <#{dest_id}>"
                            )
                        else:
                            summary_lines.append(
                                f"🎬 `{plat}`: rendered `{result.out_mp4.name}` ({result.duration_seconds:.1f}s; review channel not found)"
                            )
            await interaction.followup.send("\n".join(summary_lines), ephemeral=True)
        except Exception as e:
            await report_error(interaction, e, "Failed to queue Mission Board video edition")

    @app_commands.command(name="render", description="Render (or re-render) a weekly edition and post for review.")
    @app_commands.describe(
        edition_id="Edition date ID (e.g. 2026-12-15)",
        platform="Target platform (default: all configured platforms)",
        keep_caption="Preserve edited caption (default: False)",
    )
    @app_commands.choices(platform=PLATFORM_CHOICES)
    @require_any_clearance(*SOCIAL_ALLOWED_ROLES, guild_only=True)
    async def social_render(
        self,
        interaction: discord.Interaction,
        edition_id: str,
        platform: str = "all",
        keep_caption: bool = False,
    ):
        try:
            await interaction.response.defer(ephemeral=True)
            edition = await social_editions_store.get_async(edition_id)
            if not edition:
                return await interaction.followup.send(f"❌ Edition `{edition_id}` not found.", ephemeral=True)

            targets = (
                list(dict.fromkeys(list(edition.platforms.keys()) + list(config.SOCIAL_VIDEO_PLATFORMS)))
                if platform == "all"
                else [platform]
            )
            chan = resolve_text_channel(interaction.guild, config.SOCIAL_MEDIA_CHANNEL)
            summary_lines: list[str] = []

            for plat in targets:
                lock = _get_edition_lock(edition_id, plat)
                if lock.locked():
                    summary_lines.append(f"⏳ `{plat}` is already being rendered or published.")
                    continue
                async with lock:
                    updated_ed, result, export = await render_edition_platform(
                        edition_id, platform=plat, keep_existing_caption=keep_caption
                    )
                    audio_tag = f"🎵 `{result.audio_track}`" if result.audio_track else "⚠️ silent audio"
                    if not chan:
                        summary_lines.append(
                            f"✅ `{plat}`: rendered `{result.out_mp4.name}` ({result.duration_seconds:.1f}s, {audio_tag}; review channel not found)"
                        )
                    else:
                        sent_msg = await post_review_card(
                            chan,
                            updated_ed,
                            platform=plat,
                            export=export,
                            status_note=_audio_status_note(result),
                        )
                        dest_id = (
                            getattr(getattr(sent_msg, "channel", None), "id", None)
                            or updated_ed.platforms[plat].review_thread_id
                            or chan.id
                        )
                        summary_lines.append(
                            f"✅ `{plat}`: rendered `{result.out_mp4.name}` ({result.duration_seconds:.1f}s, {audio_tag}) → <#{dest_id}>"
                        )

            await interaction.followup.send("\n".join(summary_lines), ephemeral=True)
        except Exception as e:
            await report_error(interaction, e, f"Failed to render edition `{edition_id}`")

    @app_commands.command(name="post-review", description="Re-post the HITL review card for an already-rendered edition.")
    @app_commands.describe(
        edition_id="Edition date ID (e.g. 2026-12-15)",
        platform="Target platform (default: all rendered platforms)",
    )
    @app_commands.choices(platform=PLATFORM_CHOICES)
    @require_any_clearance(*SOCIAL_ALLOWED_ROLES, guild_only=True)
    async def social_post_review(
        self,
        interaction: discord.Interaction,
        edition_id: str,
        platform: str = "all",
    ):
        try:
            await interaction.response.defer(ephemeral=True)
            edition = await social_editions_store.get_async(edition_id)
            if not edition or not edition.platforms:
                return await interaction.followup.send(f"❌ Edition `{edition_id}` not found.", ephemeral=True)
            chan = resolve_text_channel(interaction.guild, config.SOCIAL_MEDIA_CHANNEL)
            if not chan:
                return await interaction.followup.send(
                    f"❌ Review channel `{config.SOCIAL_MEDIA_CHANNEL}` not found.", ephemeral=True
                )

            targets = list(edition.platforms.keys()) if platform == "all" else [platform]
            posted_lines: list[str] = []
            for plat in targets:
                if plat not in edition.platforms:
                    posted_lines.append(f"⚠️ `{plat}` has not been rendered for `{edition_id}` yet.")
                    continue
                lock = _get_edition_lock(edition_id, plat)
                async with lock:
                    fresh = await social_editions_store.get_async(edition_id)
                    if not fresh or plat not in fresh.platforms:
                        continue
                    export = await _load_export_optional(fresh)
                    sent_msg = await post_review_card(chan, fresh, platform=plat, export=export)
                    dest_id = (
                        getattr(getattr(sent_msg, "channel", None), "id", None)
                        or fresh.platforms[plat].review_thread_id
                        or chan.id
                    )
                    posted_lines.append(f"✅ Posted `{plat}` review card for `{edition_id}` in <#{dest_id}>.")

            await interaction.followup.send("\n".join(posted_lines), ephemeral=True)
        except Exception as e:
            await report_error(interaction, e, f"Failed to post review for `{edition_id}`")


async def setup(bot: commands.Bot):
    await bot.add_cog(SocialPublishingCog(bot))
