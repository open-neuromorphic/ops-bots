import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import pytest

import config
from cogs.menu_scribe import (
    ScribeMenuCog,
    handle_bundle_build,
    handle_digest_run,
    handle_guide_back,
    handle_guide_show,
    handle_main_screen,
    handle_nav_bundles,
    handle_nav_digests,
    handle_nav_maintenance,
    handle_sync_now,
)
from context_engine.library_index import ContextLibrary
from models.meta import LibrarySyncState
from pipeline.ingest.sync_manager import SYNC_STATE_KEY, sync_status_store
from utils.menu_framework import MenuSession, render_screen


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCES_DIR", str(tmp_path / "sources"))
    monkeypatch.setattr(config, "EC_MEETINGS_DIR", str(tmp_path / "sources" / "ec_meetings"))
    monkeypatch.setattr(config, "FIREFLIES_DIR", str(tmp_path / "sources" / "fireflies"))
    monkeypatch.setattr(config, "FIREFLIES_RAW_DIR", str(tmp_path / "sources" / "fireflies" / "raw"))
    monkeypatch.setattr(config, "FIREFLIES_FMT_DIR", str(tmp_path / "sources" / "fireflies" / "formatted"))
    monkeypatch.setattr(config, "DISCORD_LOGS_DIR", str(tmp_path / "sources" / "discord"))
    monkeypatch.setattr(config, "ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(config, "DIGESTS_DIR", str(tmp_path / "artifacts" / "digests"))
    monkeypatch.setattr(config, "SUMMARIES_DIR", str(tmp_path / "artifacts" / "summaries"))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))

    ContextLibrary._instance = None
    yield tmp_path
    ContextLibrary._instance = None


def _component_interaction():
    interaction = MagicMock()
    interaction.type = discord.InteractionType.component
    interaction.user = MagicMock(name="alice", id=1, send=AsyncMock())
    interaction.user.name = "alice"
    interaction.client = MagicMock()
    responses = [False] + [True] * 20
    state = {"idx": 0}

    def _is_done():
        return responses[min(state["idx"], len(responses) - 1)]

    async def _edit_msg(**kwargs):
        state["idx"] += 1

    interaction.response.is_done.side_effect = _is_done
    interaction.response.edit_message = AsyncMock(side_effect=_edit_msg)
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction


def test_scribe_menu_screens_have_valid_button_rows_and_guides(isolated_env):
    async def _run():
        session = MenuSession(session_id="scribe01", bot_id="onm-scribe", owner_id=1)
        for handler in (handle_main_screen, handle_nav_bundles, handle_nav_digests, handle_nav_maintenance):
            inter = _component_interaction()
            await handler(inter, session)
            inter.response.send_message.assert_not_called()
            inter.followup.send.assert_not_called()
            kwargs = inter.response.edit_message.await_args.kwargs
            assert kwargs["embed"] is None
            assert len(kwargs["view"].children) <= 25

        inter_guide = _component_interaction()
        await handle_nav_bundles(inter_guide, session)
        assert session.current_screen == "BUNDLES"

        inter_show = _component_interaction()
        await handle_guide_show(inter_show, session)
        assert session.current_screen == "GUIDE"
        assert session.previous_screen == "BUNDLES"
        assert "Build Context Bundle" in inter_show.response.edit_message.await_args.kwargs["content"]

        inter_back = _component_interaction()
        await handle_guide_back(inter_back, session)
        assert session.current_screen == "BUNDLES"

    asyncio.run(_run())


def test_scribe_bundle_build_auto_prepares_and_attaches_inline(isolated_env):
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    ff_fmt.mkdir(parents=True, exist_ok=True)
    meta_dir = Path(config.META_DIR)
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "entity_glossary.json").write_text("{}", encoding="utf-8")

    now_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    old_date = "2026-09-10"
    src_old = ff_fmt / f"{old_date}_onr.txt"
    src_old.write_text("Old ONR meeting transcript content. " * 250, encoding="utf-8")

    lib = ContextLibrary()
    lib.add_or_update(
        "fireflies:onr1",
        title="ONR Weekly",
        date=old_date,
        source_type="meeting_transcript",
        category_tag="onr-meeting",
        source_path=str(src_old),
        audience_tier="onr_dev",
    )

    out_bundle = isolated_env / "artifacts" / "bundles" / f"onm_context_onr_dev_{now_date}.xml"
    out_bundle.parent.mkdir(parents=True, exist_ok=True)
    out_bundle.write_text("<onm_context_bundle>OK</onm_context_bundle>", encoding="utf-8")

    sync_status_store.put(
        SYNC_STATE_KEY,
        LibrarySyncState(last_full_sync_at=datetime.now(timezone.utc).isoformat()),
    )

    session = MenuSession(
        session_id="scribe02",
        bot_id="onm-scribe",
        owner_id=1,
        data_context={"bundle_profile": "hybrid", "bundle_tier": "onr_dev", "bundle_since": "all"},
    )
    inter = _component_interaction()

    with patch("pipeline.ingest.sync_manager.sync_recent_discord_months", AsyncMock(return_value=(0, []))) as m_disc, \
         patch("cogs.menu_scribe.ensure_guide_fresh", AsyncMock(return_value=(meta_dir / "guide_context.md", False))) as m_guide, \
         patch("cogs.menu_scribe.summarize_stale_transcripts", AsyncMock(return_value=1)) as m_sum, \
         patch("cogs.menu_scribe.build_bundle", AsyncMock(return_value=("<bundle />", str(out_bundle), 42))) as m_build:
        asyncio.run(handle_bundle_build(inter, session))

    m_disc.assert_not_awaited()
    m_guide.assert_not_awaited()
    m_sum.assert_awaited_once()
    assert m_sum.await_args.kwargs["max_tier"] == "onr_dev"
    assert m_sum.await_args.kwargs["older_than_days"] == 30
    m_build.assert_awaited_once()

    inter.response.send_message.assert_not_called()
    inter.followup.send.assert_not_called()
    inter.user.send.assert_not_called()

    final_kwargs = inter.edit_original_response.await_args.kwargs
    assert len(final_kwargs["attachments"]) == 1
    assert final_kwargs["attachments"][0].filename == out_bundle.name
    assert "Bundle Built" in final_kwargs["content"]
    assert session.last_artifact_path == str(out_bundle)


def test_scribe_digest_run_attaches_markdown_and_surfaces_review_button(isolated_env):
    digest_dir = Path(config.DIGESTS_DIR)
    digest_dir.mkdir(parents=True, exist_ok=True)
    digest_file = digest_dir / "ec_transcript_2026-12.md"
    digest_file.write_text("---\ndate_generated: 2026-12-14\n---\n\n## Key Decisions\n- Shipped UX", encoding="utf-8")

    queue_path = Path(config.META_DIR) / "pending_review.json"
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.write_text(json.dumps([{"thread_id": "ux-revamp", "status": "active", "date": "2026-12-14", "history_note": "Ready"}]), encoding="utf-8")

    sync_status_store.put(
        SYNC_STATE_KEY,
        LibrarySyncState(last_full_sync_at=datetime.now(timezone.utc).isoformat()),
    )

    session = MenuSession(
        session_id="scribe03",
        bot_id="onm-scribe",
        owner_id=1,
        data_context={"digest_source": "ec_transcript", "digest_month": "2026-12"},
    )
    inter = _component_interaction()

    with patch("cogs.menu_scribe.ensure_guide_fresh", AsyncMock(return_value=(Path(config.META_DIR) / "guide_context.md", False))), \
         patch("cogs.menu_scribe.run_monthly_digest", AsyncMock(return_value=(digest_file, 1))):
        asyncio.run(handle_digest_run(inter, session))

    inter.response.send_message.assert_not_called()
    inter.followup.send.assert_not_called()
    final_kwargs = inter.edit_original_response.await_args.kwargs
    assert len(final_kwargs["attachments"]) == 1
    assert final_kwargs["attachments"][0].filename == "ec_transcript_2026-12.md"
    assert "Queued **1** ledger proposal(s)" in final_kwargs["content"]

    labels = [c.label for c in final_kwargs["view"].children]
    assert any("Review Proposals (1)" in lbl for lbl in labels)
    assert "📩 Also DM Me" in labels


def test_scribe_sync_now_updates_in_place_and_registers_all_actions(isolated_env):
    async def _run():
        bot = MagicMock()
        bot.menu_registry = {}
        with patch("cogs.menu_scribe.ScribeMenuCog.fireflies_poll_task"), \
             patch("cogs.menu_scribe.ScribeMenuCog.daily_library_sync_task"):
            cog = ScribeMenuCog(bot)

        assert "bundle_build" in bot.menu_registry
        assert "digest_run" in bot.menu_registry
        assert "guide_show" in bot.menu_registry
        assert "dm_artifact" in bot.menu_registry

        session = MenuSession(session_id="scribe04", bot_id="onm-scribe", owner_id=1)
        inter = _component_interaction()

        with patch("pipeline.ingest.sync_manager.sync_recent_discord_months", AsyncMock(return_value=(1, []))), \
             patch("pipeline.ingest.sync_manager.sync_snapshots", AsyncMock(return_value=(1, 0, "ok"))), \
             patch("pipeline.ingest.sync_manager.sync_all_sources", return_value=(2, 0, "ok")), \
             patch.object(config, "FIREFLIES_API_KEY", None):
            await handle_sync_now(inter, session)

        inter.response.send_message.assert_not_called()
        inter.followup.send.assert_not_called()
        final_kwargs = inter.edit_original_response.await_args.kwargs
        assert "Full Sync Complete" in final_kwargs["content"]
        view = render_screen(session, MagicMock(buttons=[]))
        assert view is not None
        assert len(cog.bot.menu_registry) >= 25

    asyncio.run(_run())
