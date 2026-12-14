import asyncio
import logging
import uuid
from typing import List

import discord
from discord import app_commands
from discord.ext import commands
from pydantic import BaseModel

import config
from cogs.onr_research import submit_arxiv_for_qa
from models.onr import ArxivPaper, ONRState
from pipeline.onr.orchestrator import onr_papers_store, onr_stats_store
from pipeline.onr.scraper import fetch_and_filter_new_papers
from services.cache import get as cache_get
from utils.checks import require_clearance
from utils.discord_utils import report_error, resolve_text_channel
from utils.menu_caching import fetch_with_cache
from utils.menu_framework import (
    ButtonSpec,
    MenuButton,
    MenuSession,
    ScreenSpec,
    WorkspaceProgress,
    append_status_banner,
    defer_workspace,
    render_guide_screen,
    render_screen,
    session_store,
    update_menu_message,
)

logger = logging.getLogger(__name__)

FILTER_LABELS = {
    "ALL": "All",
    "SUBMITTED": "Submitted",
    "PROPOSED": "Proposed",
    "ACTIVE": "Active",
    "COMPLETED": "Completed",
    "EXPIRED": "Expired",
    "REJECTED": "Rejected",
}

RESEARCH_GUIDES: dict[str, tuple[str, str]] = {
    "MAIN": (
        "Open Research Explorer",
        "- **📊 Review Pipeline:** Inspect all tracked ONR papers filtered by lifecycle status (`Submitted`, `Proposed`, `Active`, `Completed`, `Expired`, `Rejected`).\n"
        "- **🌐 arXiv Discovery:** Browse recent open-access arXiv papers matching the ONR query and submit strong matches into QA review.",
    ),
    "PAPER_LIST": (
        "Paper List & Filters",
        "- **🔄 Refresh:** Re-polls arXiv (Discovery) or refreshes SQLite pipeline state.\n"
        "- **Filter Chips:** Switch status buckets in Review Pipeline mode without losing your session.\n"
        "- **View [ N ]:** Opens full abstract, metrics, and submission/thread links.",
    ),
    "PAPER_DETAIL": (
        "Paper Detail & QA Submission",
        "- **✨ Submit to QA Pipeline:** Verifies open-access license (`CC BY`, `CC0`, etc. — closed arXiv-only licenses are rejected) and posts to the QA reviewers channel for approval.\n"
        "- **Lifecycle:** `Submitted` (QA) → `Proposed` (`🔥` votes, `💬` opens a discussion thread) → `Active` → `Completed` (logged handoff) / `Expired`.",
    ),
}


class CachedPaperList(BaseModel):
    papers: List[ArxivPaper]


def _get_number_text(index: int) -> str:
    return f"[ {index + 1} ]"


def _consume_banner(session: MenuSession) -> str | None:
    banner = session.status_banner
    session.status_banner = None
    return banner


async def _fetch_recent_papers() -> CachedPaperList:
    papers = await fetch_and_filter_new_papers(
        query=config.ARXIV_CURRENT_QUERY,
        max_results=30,
        skip_cached=False,
        save_to_cache=False,
    )
    return CachedPaperList(papers=papers)


async def _resolve_paper(mode: str, payload: str) -> tuple[ArxivPaper | None, ONRState | None]:
    if mode == "discovery":
        cached_path = await asyncio.to_thread(cache_get, "recent_papers.json", "menu_data")
        paper = None
        if cached_path:
            try:
                raw = await asyncio.to_thread(cached_path.read_text, encoding="utf-8")
                data = CachedPaperList.model_validate_json(raw)
                paper = next((p for p in data.papers if p.arxiv_id == payload), None)
            except Exception:
                paper = None
        if paper is None:
            data = await fetch_with_cache("recent_papers", _fetch_recent_papers, CachedPaperList, 3600, force_refresh=True)
            paper = next((p for p in data.papers if p.arxiv_id == payload), None)
        state = await onr_stats_store.get_async(payload) if paper else None
        return paper, state

    paper = await onr_papers_store.get_async(payload)
    state = await onr_stats_store.get_async(payload)
    return paper, state


def _resolve_state_url(guild: discord.Guild | None, state: ONRState) -> tuple[str, str]:
    guild_id = guild.id if guild else config.DISCORD_GUILD_ID
    research_chan = resolve_text_channel(guild, config.ONR_RESEARCH_CHANNEL)
    qa_chan = resolve_text_channel(guild, config.ONR_REVIEWERS_CHANNEL)
    research_id = research_chan.id if research_chan else 0
    qa_id = qa_chan.id if qa_chan else 0

    if state.thread_id:
        return "Thread", f"https://discord.com/channels/{guild_id}/{state.thread_id}"
    if state.status in ("submitted", "rejected") and qa_id:
        return "QA Post", f"https://discord.com/channels/{guild_id}/{qa_id}/{state.message_id}"
    if research_id:
        return "Feed Post", f"https://discord.com/channels/{guild_id}/{research_id}/{state.message_id}"
    return "Post", ""


async def handle_main_screen(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    session.current_screen = "MAIN"
    banner = _consume_banner(session)
    await session_store.put_async(session.session_id, session)

    all_states = [s for s in await onr_stats_store.list_all_async() if s.arxiv_id != "latest_paper"]
    counts = {k: 0 for k in FILTER_LABELS if k != "ALL"}
    for s in all_states:
        st = s.status.upper()
        if st in counts:
            counts[st] += 1

    content = (
        "🔍 **Open Research Workspace**\n\n"
        f"**Tracked Papers:** `{len(all_states)}` total | "
        f"`{counts['SUBMITTED']}` submitted | `{counts['PROPOSED']}` proposed | "
        f"`{counts['ACTIVE']}` active | `{counts['COMPLETED']}` completed\n"
        "*Select a module below to browse recent open-access arXiv papers or manage tracked discussions.*"
    )
    content = append_status_banner(content, banner)

    spec = ScreenSpec(
        content=content,
        embed=None,
        attachments=[],
        clear_attachments=True,
        buttons=[
            ButtonSpec(
                label="📊 Review Pipeline",
                action="set_mode",
                payload="active",
                style=discord.ButtonStyle.primary,
                row=0,
            ),
            ButtonSpec(
                label="🌐 arXiv Discovery",
                action="set_mode",
                payload="discovery",
                style=discord.ButtonStyle.primary,
                row=0,
            ),
            ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=1),
            ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=1),
        ],
    )
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_set_mode(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    session.data_context["mode"] = payload or "discovery"
    session.page = 0
    session.filter_mode = "ALL"
    await render_paper_list(interaction, session)


async def render_paper_list(interaction: discord.Interaction, session: MenuSession, force_refresh: bool = False):
    await defer_workspace(interaction)
    mode = session.data_context.get("mode", "discovery")
    items_per_page = 5
    banner = _consume_banner(session)

    if mode == "discovery":
        data = await fetch_with_cache(
            cache_key="recent_papers",
            fetch_coro=_fetch_recent_papers,
            model_cls=CachedPaperList,
            ttl_seconds=3600,
            force_refresh=force_refresh,
        )
        papers = data.papers
        max_page = max(0, (len(papers) - 1) // items_per_page)
        session.page = max(0, min(session.page, max_page))

        start_idx = session.page * items_per_page
        page_papers = papers[start_idx:start_idx + items_per_page]

        content = f"🔍 **Open Research  ›  arXiv Discovery** (Page {session.page + 1}/{max_page + 1})\n\n"
        if not papers:
            content += "*No recent open-source papers found matching query.*"
        else:
            for idx, paper in enumerate(page_papers):
                authors = ", ".join(paper.authors)
                content += f"**{_get_number_text(idx)}** **{paper.title}**\n"
                content += f"└ 👥 {authors} | 📅 {paper.published_date.split('T')[0]} | 🔗 [arXiv](<{paper.url}>)\n\n"

        buttons = [
            ButtonSpec(label="◀ Home", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="🔄 Refresh", action="refresh_papers", style=discord.ButtonStyle.primary, row=0),
            ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
            ButtonSpec(label="◀ Prev", action="paper_page_prev", style=discord.ButtonStyle.secondary, row=1, disabled=(session.page == 0)),
            ButtonSpec(label="Next ▶", action="paper_page_next", style=discord.ButtonStyle.secondary, row=1, disabled=(session.page >= max_page)),
        ]
        for idx, paper in enumerate(page_papers):
            buttons.append(
                ButtonSpec(
                    label=f"View {_get_number_text(idx)}",
                    action="view_paper",
                    payload=paper.arxiv_id,
                    style=discord.ButtonStyle.success,
                    row=2,
                )
            )
    else:
        all_states = await onr_stats_store.list_all_async()
        valid_states = [s for s in all_states if s.arxiv_id != "latest_paper"]

        state_counts = {k: 0 for k in FILTER_LABELS}
        for s in valid_states:
            st = s.status.upper()
            if st in state_counts:
                state_counts[st] += 1
            state_counts["ALL"] += 1

        if session.filter_mode != "ALL":
            active_states = [s for s in valid_states if s.status.upper() == session.filter_mode]
        else:
            active_states = valid_states

        active_states.sort(key=lambda s: s.proposed_at, reverse=True)
        max_page = max(0, (len(active_states) - 1) // items_per_page)
        session.page = max(0, min(session.page, max_page))

        start_idx = session.page * items_per_page
        page_states = active_states[start_idx:start_idx + items_per_page]

        current_filter_label = FILTER_LABELS.get(session.filter_mode, session.filter_mode)
        content = (
            f"🔍 **Open Research  ›  Review Pipeline**\n"
            f"*Filter: {current_filter_label} ({state_counts[session.filter_mode]}) | Page {session.page + 1}/{max_page + 1}*\n\n"
        )

        if not active_states:
            content += "*No papers found for this filter.*"
        else:
            for idx, state in enumerate(page_states):
                paper = await onr_papers_store.get_async(state.arxiv_id)
                title = paper.title if paper else f"Unknown Paper ({state.arxiv_id})"
                state_label = FILTER_LABELS.get(state.status.upper(), state.status.upper())
                label, url = _resolve_state_url(interaction.guild, state)
                link_str = f"[🔗 {label}](<{url}>)" if url else label

                content += f"**{_get_number_text(idx)}** **{title}**\n"
                content += f"└ State: `{state_label}` | 💬 {state.thread_messages} | 👥 {len(state.participants)} | 🔥 {state.thumbs_up} | {link_str}\n\n"

        buttons = [
            ButtonSpec(label="◀ Home", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="🔄 Refresh", action="refresh_papers", style=discord.ButtonStyle.primary, row=0),
            ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
            ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
        ]
        for f in ("ALL", "SUBMITTED", "PROPOSED", "ACTIVE"):
            style = discord.ButtonStyle.primary if session.filter_mode == f else discord.ButtonStyle.secondary
            buttons.append(
                ButtonSpec(label=f"{FILTER_LABELS[f]} ({state_counts[f]})", action="apply_filter", payload=f, style=style, row=1)
            )
        for f in ("COMPLETED", "EXPIRED", "REJECTED"):
            style = discord.ButtonStyle.primary if session.filter_mode == f else discord.ButtonStyle.secondary
            buttons.append(
                ButtonSpec(label=f"{FILTER_LABELS[f]} ({state_counts[f]})", action="apply_filter", payload=f, style=style, row=2)
            )
        buttons.extend([
            ButtonSpec(label="◀ Prev", action="paper_page_prev", style=discord.ButtonStyle.secondary, row=2, disabled=(session.page == 0)),
            ButtonSpec(label="Next ▶", action="paper_page_next", style=discord.ButtonStyle.secondary, row=2, disabled=(session.page >= max_page)),
        ])
        for idx, state in enumerate(page_states):
            buttons.append(
                ButtonSpec(
                    label=f"View {_get_number_text(idx)}",
                    action="view_paper",
                    payload=state.arxiv_id,
                    style=discord.ButtonStyle.success,
                    row=3,
                )
            )

    content = append_status_banner(content, banner)
    session.current_screen = "PAPER_LIST"
    await session_store.put_async(session.session_id, session)
    spec = ScreenSpec(content=content, embed=None, attachments=[], clear_attachments=True, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_paper_page_next(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    session.page += 1
    await render_paper_list(interaction, session)


async def handle_paper_page_prev(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    session.page -= 1
    await render_paper_list(interaction, session)


async def handle_refresh_papers(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    await render_paper_list(interaction, session, force_refresh=True)


async def handle_apply_filter(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    if payload:
        session.filter_mode = payload
        session.page = 0
    await render_paper_list(interaction, session)


async def handle_view_paper(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    await defer_workspace(interaction)
    arxiv_id = payload or session.data_context.get("current_paper")
    if not arxiv_id:
        return await render_paper_list(interaction, session)

    mode = session.data_context.get("mode", "discovery")
    paper, state = await _resolve_paper(mode, arxiv_id)
    if not paper:
        session.status_banner = f"❌ Paper `{arxiv_id}` was not found. Cache was refreshed."
        return await render_paper_list(interaction, session)

    session.data_context["current_paper"] = paper.arxiv_id
    session.current_screen = "PAPER_DETAIL"
    banner = _consume_banner(session)
    await session_store.put_async(session.session_id, session)

    authors = ", ".join(paper.authors)
    content = (
        f"🔍 **Open Research  ›  {paper.arxiv_id}**\n\n"
        f"📄 **{paper.title}**\n"
        f"**Published:** `{paper.published_date.split('T')[0]}` | **Authors:** {authors}\n"
    )
    if state:
        state_label = FILTER_LABELS.get(state.status.upper(), state.status.upper())
        content += f"**Pipeline Status:** `{state_label}` | 🔥 {state.thumbs_up} | 💬 {state.thread_messages} | 👥 {len(state.participants)}\n"

    excerpt = paper.summary[:1200] + ("..." if len(paper.summary) > 1200 else "")
    content += f"\n**Abstract:**\n```text\n{excerpt}\n```"
    content = append_status_banner(content, banner)

    buttons = [
        ButtonSpec(label="◀ List", action="nav_list", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔄 Refresh", action="view_paper", payload=paper.arxiv_id, style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔗 arXiv", action="noop", url=paper.url, row=0),
        ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
    ]

    if paper.pdf_url:
        buttons.append(ButtonSpec(label="📄 PDF", action="noop", url=paper.pdf_url, row=1))

    if state:
        label, url = _resolve_state_url(interaction.guild, state)
        if url:
            buttons.append(ButtonSpec(label=f"🔗 Open {label}", action="noop", url=url, row=1))
    elif mode == "discovery":
        buttons.append(
            ButtonSpec(
                label="✨ Submit to QA Pipeline",
                action="submit_paper",
                payload=paper.arxiv_id,
                style=discord.ButtonStyle.primary,
                row=1,
            )
        )

    spec = ScreenSpec(content=content, embed=None, attachments=[], clear_attachments=True, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_nav_list(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    await render_paper_list(interaction, session)


async def handle_submit_paper(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    arxiv_id = payload or session.data_context.get("current_paper")
    if not arxiv_id:
        return await render_paper_list(interaction, session)

    steps = [
        "Verify Open-Access License & Fetch Metadata",
        "Post to QA Reviewers Channel & Save State",
    ]
    progress = WorkspaceProgress(interaction, session, steps, f"Open Research  ›  Submit {arxiv_id}")
    await progress.update(0, "🟦", detail="Checking arXiv & license", force=True)

    try:
        arxiv_url = f"https://arxiv.org/abs/{arxiv_id}"
        _, msg, _ = await submit_arxiv_for_qa(interaction.guild, interaction.user, arxiv_url)
        await progress.update(0, "🟩")
        await progress.update(1, "🟩")
        session.status_banner = msg
    except Exception as e:
        logger.exception(f"Workspace paper submission failed for {arxiv_id}: {e}")
        session.status_banner = f"❌ Failed to submit paper: {e}"

    await handle_view_paper(interaction, session, arxiv_id)


async def handle_guide_show(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    key = session.current_screen if session.current_screen in RESEARCH_GUIDES else "MAIN"
    title, body = RESEARCH_GUIDES[key]
    await render_guide_screen(interaction, session, title, body)


SCREEN_HANDLERS = {
    "MAIN": handle_main_screen,
    "PAPER_LIST": render_paper_list,
    "PAPER_DETAIL": handle_view_paper,
}


async def handle_guide_back(interaction: discord.Interaction, session: MenuSession, payload: str | None = None):
    target = session.previous_screen or "MAIN"
    handler = SCREEN_HANDLERS.get(target, handle_main_screen)
    await handler(interaction, session)


class ResearchMenuCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        logger.info("ResearchMenuCog loaded.")
        self.bot.add_dynamic_items(MenuButton)

        if not hasattr(self.bot, "menu_registry"):
            self.bot.menu_registry = {}

        self.bot.menu_registry.update({
            "nav_main": handle_main_screen,
            "nav_list": handle_nav_list,
            "set_mode": handle_set_mode,
            "paper_page_next": handle_paper_page_next,
            "paper_page_prev": handle_paper_page_prev,
            "refresh_papers": handle_refresh_papers,
            "apply_filter": handle_apply_filter,
            "view_paper": handle_view_paper,
            "submit_paper": handle_submit_paper,
            "guide_show": handle_guide_show,
            "guide_back": handle_guide_back,
        })

    @app_commands.command(name="onm-research", description="Interactive ONR Research Explorer (List/Detail Paradigm).")
    @require_clearance("volunteer_technical", guild_only=True)
    async def research_menu(self, interaction: discord.Interaction):
        try:
            session = MenuSession(
                session_id=str(uuid.uuid4())[:8],
                bot_id="onm-research",
                owner_id=interaction.user.id,
            )
            await session_store.put_async(session.session_id, session)
            await defer_workspace(interaction)
            await handle_main_screen(interaction, session)
        except Exception as e:
            await report_error(interaction, e, "Failed to launch research menu")


async def setup(bot: commands.Bot):
    await bot.add_cog(ResearchMenuCog(bot))
