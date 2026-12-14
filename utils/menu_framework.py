import asyncio
import gzip
import io
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List
import discord
from pydantic import BaseModel, Field, ConfigDict, field_validator

from services.state_store import TypedStateStore

logger = logging.getLogger(__name__)

DISCORD_MSG_CHAR_LIMIT = 1980
DISCORD_MAX_ATTACHMENT_BYTES = 19 * 1024 * 1024


class MenuSession(BaseModel):
    session_id: str
    bot_id: str
    owner_id: int
    current_screen: str = "MAIN"
    previous_screen: str | None = None
    page: int = 0
    filter_mode: str = "ALL"
    status_banner: str | None = None
    last_artifact_path: str | None = None
    last_artifact_name: str | None = None
    data_context: Dict[str, Any] = Field(default_factory=dict)


session_store = TypedStateStore(MenuSession, "ui_sessions")


class ButtonSpec(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    label: str
    action: str
    payload: str | None = None
    style: int = 2
    row: int = 0
    disabled: bool = False
    url: str | None = None

    @field_validator("style", mode="before")
    @classmethod
    def _coerce_style(cls, v):
        if hasattr(v, "value"):
            return v.value
        return int(v)


class ScreenSpec(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    content: str
    embed: Any | None = None
    attachments: List[Any] = Field(default_factory=list)
    clear_attachments: bool = True
    buttons: List[ButtonSpec] = Field(default_factory=list)


def truncate_discord_content(text: str, limit: int = DISCORD_MSG_CHAR_LIMIT) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n… *(truncated)*"
    clipped = text[: max(0, limit - len(suffix) - 5)].rstrip()
    if clipped.count("```") % 2 == 1:
        clipped += "\n```"
    return clipped + suffix


def append_status_banner(content: str, banner: str | None) -> str:
    if not banner:
        return content
    return f"{content.rstrip()}\n\n---\n{banner}"


async def defer_workspace(interaction: discord.Interaction) -> None:
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)


async def prepare_workspace_attachment(
    file_path: str | Path,
    filename: str | None = None,
    max_bytes: int = DISCORD_MAX_ATTACHMENT_BYTES,
) -> tuple[discord.File | None, str, bool, str | None]:
    p = Path(file_path)
    if not p.exists():
        return None, filename or p.name, False, f"File `{p.name}` no longer exists on disk."

    target_name = filename or p.name
    raw_bytes = await asyncio.to_thread(p.read_bytes)
    if len(raw_bytes) <= max_bytes:
        return discord.File(io.BytesIO(raw_bytes), filename=target_name), target_name, False, None

    gz_bytes = await asyncio.to_thread(gzip.compress, raw_bytes, 6)
    gz_name = f"{target_name}.gz"
    if len(gz_bytes) <= max_bytes:
        return discord.File(io.BytesIO(gz_bytes), filename=gz_name), gz_name, True, None

    size_mb = len(gz_bytes) / (1024 * 1024)
    return (
        None,
        target_name,
        False,
        f"Compressed archive `{gz_name}` ({size_mb:.1f} MB) exceeds Discord's upload limit; saved on host disk.",
    )


async def dm_workspace_artifact(interaction: discord.Interaction, session: MenuSession) -> tuple[bool, str]:
    if not session.last_artifact_path:
        return False, "ℹ️ No generated file in this workspace to DM yet."
    file_obj, final_name, was_gz, err = await prepare_workspace_attachment(
        session.last_artifact_path, session.last_artifact_name
    )
    if not file_obj:
        return False, f"❌ {err}"
    try:
        note = " (gzip-compressed)" if was_gz else ""
        await interaction.user.send(
            content=f"📎 Here is a copy of `{final_name}`{note} from your workspace:",
            file=file_obj,
        )
        return True, f"📩 Sent `{final_name}` to your DMs."
    except discord.Forbidden:
        return False, "❌ Could not DM you (your server DMs are disabled)."
    except Exception as e:
        return False, f"❌ DM failed: {e}"


class MenuButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"m:(?P<bot>[a-z-]+):(?P<act>[a-z_]+):(?P<sid>[a-zA-Z0-9]+)(?::(?P<pld>.+))?",
):
    def __init__(
        self,
        bot_id: str,
        action: str,
        session_id: str,
        label: str,
        style: int,
        row: int,
        disabled: bool = False,
        payload: str | None = None,
    ):
        self.bot_id = bot_id[:15]
        self.action = action
        self.session_id = session_id
        self.payload = payload

        custom_id = f"m:{self.bot_id}:{action}:{session_id}"
        if payload:
            custom_id += f":{payload}"

        if len(custom_id) > 100:
            logger.error(f"Button Custom ID too long ({len(custom_id)}): {custom_id}")
            excess = len(custom_id) - 100
            if payload and len(payload) > excess:
                custom_id = f"m:{self.bot_id}:{action}:{session_id}:{payload[:-excess]}"
            else:
                custom_id = custom_id[:100]

        button_style = discord.ButtonStyle(style) if isinstance(style, int) else style
        super().__init__(
            discord.ui.Button(label=label, style=button_style, custom_id=custom_id, row=row, disabled=disabled)
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item, match: re.Match[str]):
        return cls(
            match.group("bot"),
            match.group("act"),
            match.group("sid"),
            item.label or "",
            item.style.value,
            item.row or 0,
            disabled=item.disabled,
            payload=match.group("pld"),
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        session = await session_store.get_async(self.session_id)
        if session and session.owner_id != interaction.user.id:
            await interaction.response.send_message(
                "❌ This menu session belongs to another user. Please run the command yourself.",
                ephemeral=True,
            )
            return False
        return True

    async def callback(self, interaction: discord.Interaction):
        if self.action == "close_session":
            await session_store.delete_async(self.session_id)
            try:
                if not interaction.response.is_done():
                    await interaction.response.defer()
                await interaction.delete_original_response()
            except Exception:
                try:
                    await interaction.edit_original_response(
                        content="✅ Workspace closed.", view=None, embed=None, attachments=[]
                    )
                except Exception:
                    pass
            return

        if self.action == "noop":
            if not interaction.response.is_done():
                await interaction.response.defer()
            return

        session = await session_store.get_async(self.session_id)
        if not session:
            expired_msg = "❌ Workspace session expired. Re-run the slash command to open a fresh workspace."
            if interaction.response.is_done():
                await interaction.edit_original_response(content=expired_msg, view=None, embed=None, attachments=[])
            else:
                await interaction.response.edit_message(content=expired_msg, view=None, embed=None, attachments=[])
            return

        registry = getattr(interaction.client, "menu_registry", {})
        if self.action in registry:
            try:
                await registry[self.action](interaction, session, self.payload)
            except Exception as e:
                await handle_workspace_error(interaction, session, e, f"Action `{self.action}` failed")
        else:
            await handle_workspace_error(
                interaction, session, RuntimeError(f"Unknown action: {self.action}"), "Navigation error"
            )


def render_screen(session: MenuSession, spec: ScreenSpec) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for btn in spec.buttons:
        if btn.url:
            view.add_item(discord.ui.Button(label=btn.label, url=btn.url, row=btn.row, disabled=btn.disabled))
        else:
            view.add_item(
                MenuButton(
                    session.bot_id,
                    btn.action,
                    session.session_id,
                    btn.label,
                    btn.style,
                    btn.row,
                    btn.disabled,
                    btn.payload,
                ).item
            )
    return view


async def update_menu_message(interaction: discord.Interaction, spec: ScreenSpec, view: discord.ui.View):
    content = re.sub(r"\[([^\]]+)\]\((?!<)(https?://[^\)]+)\)", r"[\1](<\2>)", spec.content)
    content = truncate_discord_content(content)

    kwargs: Dict[str, Any] = {
        "content": content,
        "view": view,
        "embed": spec.embed,
    }
    if spec.attachments:
        kwargs["attachments"] = spec.attachments
    elif spec.clear_attachments:
        kwargs["attachments"] = []

    if interaction.response.is_done():
        await interaction.edit_original_response(**kwargs)
    elif getattr(interaction, "type", None) == discord.InteractionType.application_command:
        send_kwargs: Dict[str, Any] = {
            "content": content,
            "view": view,
            "ephemeral": True,
        }
        if spec.embed is not None:
            send_kwargs["embed"] = spec.embed
        if spec.attachments:
            send_kwargs["files"] = spec.attachments
        await interaction.response.send_message(**send_kwargs)
    else:
        await interaction.response.edit_message(**kwargs)


class WorkspaceProgress:
    """Renders live multi-step job progress directly inside the active workspace message."""

    def __init__(self, interaction: discord.Interaction, session: MenuSession, steps: List[str], title: str):
        self.interaction = interaction
        self.session = session
        self.steps = list(steps)
        self.states = ["⬛"] * len(steps)
        self.details: dict[int, str] = {}
        self.title = title
        self.last_update = 0.0
        self.token_expired = False

    async def update(self, index: int, state: str, detail: str | None = None, force: bool = False) -> None:
        if index < 0 or index >= len(self.steps) or self.token_expired:
            return
        self.states[index] = state
        if detail is not None:
            self.details[index] = detail
        elif state == "🟩":
            self.details.pop(index, None)

        now = time.monotonic()
        if not force and state != "🟩" and (now - self.last_update) < 0.9:
            return
        self.last_update = now

        lines = []
        for i, step in enumerate(self.steps):
            suffix = f" — *{self.details[i]}*" if i in self.details else ""
            lines.append(f"{self.states[i]} **{i + 1}.** {step}{suffix}")

        spec = ScreenSpec(
            content=f"⚙️ **{self.title}**\n\n" + "\n".join(lines),
            embed=None,
            attachments=[],
            clear_attachments=True,
            buttons=[
                ButtonSpec(
                    label="⏳ Working in workspace...",
                    action="noop",
                    style=discord.ButtonStyle.secondary,
                    row=0,
                    disabled=True,
                )
            ],
        )
        try:
            await update_menu_message(self.interaction, spec, render_screen(self.session, spec))
        except discord.NotFound:
            self.token_expired = True
        except discord.HTTPException as e:
            if e.status in (401, 404) or getattr(e, "code", None) in (10015, 50027):
                self.token_expired = True
            else:
                logger.debug(f"WorkspaceProgress edit error: {e}")
        except Exception as e:
            logger.debug(f"WorkspaceProgress edit error: {e}")


async def render_guide_screen(
    interaction: discord.Interaction,
    session: MenuSession,
    screen_title: str,
    guide_markdown: str,
) -> None:
    if session.current_screen != "GUIDE":
        session.previous_screen = session.current_screen
    session.current_screen = "GUIDE"
    await session_store.put_async(session.session_id, session)

    spec = ScreenSpec(
        content=f"📘 **Workspace Guide — {screen_title}**\n\n{guide_markdown.strip()}",
        embed=None,
        attachments=[],
        clear_attachments=True,
        buttons=[
            ButtonSpec(label="◀ Back", action="guide_back", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="🏠 Home", action="nav_main", style=discord.ButtonStyle.primary, row=0),
            ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
        ],
    )
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_workspace_error(
    interaction: discord.Interaction,
    session: MenuSession | None,
    err: Exception,
    context_msg: str = "Action failed",
) -> None:
    logger.exception(f"{context_msg}: {err}")
    err_body = str(err).strip() or type(err).__name__
    content = f"❌ **{context_msg}**\n```text\n{err_body[:1400]}\n```"

    if session:
        spec = ScreenSpec(
            content=content,
            embed=None,
            attachments=[],
            clear_attachments=True,
            buttons=[
                ButtonSpec(label="🏠 Home", action="nav_main", style=discord.ButtonStyle.primary, row=0),
                ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
            ],
        )
        view = render_screen(session, spec)
    else:
        spec = ScreenSpec(content=content, embed=None, attachments=[], clear_attachments=True, buttons=[])
        view = discord.ui.View(timeout=None)

    try:
        await update_menu_message(interaction, spec, view)
    except Exception as fallback_e:
        logger.error(f"Failed to render workspace error: {fallback_e}")
