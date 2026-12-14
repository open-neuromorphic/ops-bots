import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import pytest

import config
from cogs.menu_research import (
    CachedPaperList,
    ResearchMenuCog,
    handle_guide_back,
    handle_guide_show,
    handle_main_screen,
    handle_submit_paper,
    handle_view_paper,
    render_paper_list,
)
from models.onr import ArxivPaper, ONRState
from utils.menu_framework import MenuSession


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "DISCORD_GUILD_ID", 999)
    monkeypatch.setattr(config, "ONR_RESEARCH_CHANNEL", 111)
    monkeypatch.setattr(config, "ONR_REVIEWERS_CHANNEL", 222)
    yield tmp_path


def _component_interaction():
    interaction = MagicMock()
    interaction.type = discord.InteractionType.component
    interaction.guild_id = 999
    interaction.guild = MagicMock(spec=discord.Guild)
    interaction.guild.id = 999
    interaction.user = MagicMock(id=1, mention="<@1>", send=AsyncMock())
    interaction.user.name = "alice"
    interaction.client = MagicMock()
    state = {"idx": 0}

    def _is_done():
        return state["idx"] > 0

    async def _edit_msg(**kwargs):
        state["idx"] += 1

    interaction.response.is_done.side_effect = _is_done
    interaction.response.defer = AsyncMock(side_effect=lambda **kw: state.__setitem__("idx", state["idx"] + 1))
    interaction.response.edit_message = AsyncMock(side_effect=_edit_msg)
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction


def _sample_paper(arxiv_id: str = "2612.00123") -> ArxivPaper:
    return ArxivPaper(
        arxiv_id=arxiv_id,
        title="Neuromorphic Workspace Paper",
        summary="A test abstract about spiking neural networks.",
        authors=["Alice", "Bob"],
        published_date="2026-12-10T00:00:00Z",
        url=f"https://arxiv.org/abs/{arxiv_id}",
        pdf_url=f"https://arxiv.org/pdf/{arxiv_id}",
        license="http://creativecommons.org/licenses/by/4.0/",
        is_open_license=True,
        submitted_by="auto",
    )


def test_research_menu_registers_guides_and_renders_in_workspace(isolated_env):
    async def _run():
        bot = MagicMock()
        bot.menu_registry = {}
        cog = ResearchMenuCog(bot)
        assert "guide_show" in cog.bot.menu_registry
        assert "submit_paper" in cog.bot.menu_registry

        session = MenuSession(session_id="res01", bot_id="onm-research", owner_id=1)
        inter = _component_interaction()
        with patch("cogs.menu_research.onr_stats_store.list_all_async", AsyncMock(return_value=[])):
            await handle_main_screen(inter, session)

        inter.response.send_message.assert_not_called()
        labels = [c.label for c in inter.response.edit_message.await_args.kwargs["view"].children]
        assert "📊 Review Pipeline" in labels
        assert "🌐 arXiv Discovery" in labels
        assert "❓ Guide" in labels

        inter_g = _component_interaction()
        await handle_guide_show(inter_g, session)
        assert session.current_screen == "GUIDE"
        assert session.previous_screen == "MAIN"

        inter_b = _component_interaction()
        with patch("cogs.menu_research.onr_stats_store.list_all_async", AsyncMock(return_value=[])):
            await handle_guide_back(inter_b, session)
        assert session.current_screen == "MAIN"

    asyncio.run(_run())


def test_research_submit_paper_stays_in_workspace_and_updates_detail(isolated_env):
    paper = _sample_paper("2612.00123")
    qa_state = ONRState(
        arxiv_id="2612.00123",
        status="submitted",
        message_id=7777,
        proposed_at=datetime.now(timezone.utc).isoformat(),
    )

    session = MenuSession(
        session_id="res02",
        bot_id="onm-research",
        owner_id=1,
        data_context={"mode": "discovery"},
    )
    inter = _component_interaction()

    with patch("cogs.menu_research.fetch_with_cache", AsyncMock(return_value=CachedPaperList(papers=[paper]))), \
         patch("cogs.menu_research.submit_arxiv_for_qa", AsyncMock(return_value=(True, "✅ Submitted to QA!", qa_state))), \
         patch("cogs.menu_research.onr_stats_store.get_async", AsyncMock(return_value=qa_state)), \
         patch("cogs.menu_research.resolve_text_channel", return_value=MagicMock(id=222)):
        asyncio.run(handle_submit_paper(inter, session, "2612.00123"))

    inter.response.send_message.assert_not_called()
    inter.followup.send.assert_not_called()
    final_kwargs = inter.edit_original_response.await_args.kwargs
    assert session.current_screen == "PAPER_DETAIL"
    assert "Submitted to QA" in final_kwargs["content"]
    assert "Pipeline Status:** `Submitted`" in final_kwargs["content"]
    labels = [c.label for c in final_kwargs["view"].children]
    assert "✨ Submit to QA Pipeline" not in labels
    assert "🔗 Open QA Post" in labels


def test_research_missing_paper_recovers_in_workspace_without_stray_message(isolated_env):
    session = MenuSession(
        session_id="res03",
        bot_id="onm-research",
        owner_id=1,
        data_context={"mode": "discovery"},
    )
    inter = _component_interaction()

    with patch("cogs.menu_research.fetch_with_cache", AsyncMock(return_value=CachedPaperList(papers=[]))):
        asyncio.run(handle_view_paper(inter, session, "2612.99999"))

    inter.response.send_message.assert_not_called()
    inter.followup.send.assert_not_called()
    assert session.current_screen == "PAPER_LIST"
    final_kwargs = inter.edit_original_response.await_args.kwargs
    assert "was not found" in final_kwargs["content"]
