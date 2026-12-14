import asyncio
import gzip
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import pytest

import config
from context_engine.library_index import ContextLibrary
from models.meta import LibrarySyncState
from pipeline.ingest.sync_manager import (
    SYNC_STATE_KEY,
    is_sync_fresh_state,
    run_full_library_sync,
    sync_status_store,
)
from pipeline.summarize.guide import ensure_guide_fresh, is_guide_stale
from pipeline.summarize.transcript import (
    count_stale_summaries,
    get_stale_summary_entries,
    summarize_stale_transcripts,
)
from utils.menu_framework import (
    MenuButton,
    MenuSession,
    ScreenSpec,
    WorkspaceProgress,
    dm_workspace_artifact,
    prepare_workspace_attachment,
    render_guide_screen,
    truncate_discord_content,
    update_menu_message,
)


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
    monkeypatch.setattr(config, "SUMMARIES_DIR", str(tmp_path / "artifacts" / "summaries"))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))

    ContextLibrary._instance = None
    yield tmp_path
    ContextLibrary._instance = None


def test_update_menu_message_clears_stale_embeds_and_attachments():
    async def _run():
        interaction = MagicMock()
        interaction.type = discord.InteractionType.component
        interaction.response.is_done.return_value = False
        interaction.response.edit_message = AsyncMock()
        interaction.edit_original_response = AsyncMock()

        spec = ScreenSpec(content="See [Guide](https://example.com) and details", embed=None, attachments=[])
        view = discord.ui.View(timeout=None)
        await update_menu_message(interaction, spec, view)

        kwargs = interaction.response.edit_message.await_args.kwargs
        assert "<https://example.com>" in kwargs["content"]
        assert kwargs["embed"] is None
        assert kwargs["attachments"] == []

        interaction.response.is_done.return_value = True
        fake_file = MagicMock(spec=discord.File)
        spec_with_file = ScreenSpec(content="Done", attachments=[fake_file])
        await update_menu_message(interaction, spec_with_file, view)

        edit_kwargs = interaction.edit_original_response.await_args.kwargs
        assert edit_kwargs["attachments"] == [fake_file]
        assert edit_kwargs["embed"] is None

    asyncio.run(_run())


def test_truncate_discord_content_closes_open_fence():
    body = "```text\n" + ("x" * 2500)
    clipped = truncate_discord_content(body, limit=1980)
    assert len(clipped) <= 1980
    assert clipped.count("```") == 2
    assert clipped.endswith("*(truncated)*")


def test_prepare_workspace_attachment_compresses_oversized_xml(tmp_path):
    small = tmp_path / "small.xml"
    small.write_text("<xml>hello</xml>", encoding="utf-8")
    f_small, name_small, gz_small, err_small = asyncio.run(
        prepare_workspace_attachment(small, max_bytes=1024)
    )
    assert err_small is None
    assert gz_small is False
    assert name_small == "small.xml"
    assert isinstance(f_small, discord.File)

    big = tmp_path / "big.xml"
    big.write_bytes(b"<item>neuromorphic context</item>\n" * 400)
    f_big, name_big, gz_big, err_big = asyncio.run(
        prepare_workspace_attachment(big, max_bytes=2000)
    )
    assert err_big is None
    assert gz_big is True
    assert name_big == "big.xml.gz"
    assert isinstance(f_big, discord.File)
    raw_gz = f_big.fp.read()
    assert b"neuromorphic context" in gzip.decompress(raw_gz)


def test_workspace_progress_never_spawns_followup_and_edits_in_place():
    session = MenuSession(session_id="abc12345", bot_id="onm-scribe", owner_id=1)
    interaction = MagicMock()
    interaction.type = discord.InteractionType.component
    interaction.response.is_done.side_effect = [False, True, True]
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.followup.send = AsyncMock()

    prog = WorkspaceProgress(interaction, session, ["Sync", "Compile"], "Building Bundle")
    asyncio.run(prog.update(0, "🟦", detail="Checking Discord", force=True))
    asyncio.run(prog.update(0, "🟩"))
    asyncio.run(prog.update(1, "🟩"))

    interaction.response.send_message.assert_not_called()
    interaction.followup.send.assert_not_called()
    interaction.response.edit_message.assert_awaited_once()
    assert interaction.edit_original_response.await_count == 2


def test_menu_button_custom_id_limit_and_expired_session_updates_in_place(isolated_env):
    btn = MenuButton(
        bot_id="onm-content-ops",
        action="view_issue",
        session_id="abcd1234",
        label="View",
        style=3,
        row=0,
        payload="x" * 120,
    )
    assert len(btn.item.custom_id) <= 100

    interaction = MagicMock()
    interaction.response.is_done.return_value = False
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_message = AsyncMock()
    expired_btn = MenuButton("onm-scribe", "nav_main", "missing99", "Home", 1, 0)
    asyncio.run(expired_btn.callback(interaction))
    interaction.response.send_message.assert_not_called()
    interaction.response.edit_message.assert_awaited_once()
    assert "expired" in interaction.response.edit_message.await_args.kwargs["content"].lower()


def test_guide_screen_and_dm_artifact(isolated_env):
    sample = isolated_env / "report.md"
    sample.write_text("# Report", encoding="utf-8")
    session = MenuSession(
        session_id="s1234567",
        bot_id="onm-scribe",
        owner_id=1,
        current_screen="DIGESTS",
        last_artifact_path=str(sample),
        last_artifact_name="report.md",
    )
    interaction = MagicMock()
    interaction.type = discord.InteractionType.component
    interaction.response.is_done.return_value = False
    interaction.response.edit_message = AsyncMock()
    interaction.user.send = AsyncMock()

    asyncio.run(render_guide_screen(interaction, session, "Monthly Digests", "Docs text"))
    assert session.previous_screen == "DIGESTS"
    assert session.current_screen == "GUIDE"
    kwargs = interaction.response.edit_message.await_args.kwargs
    assert "Monthly Digests" in kwargs["content"]

    ok, msg = asyncio.run(dm_workspace_artifact(interaction, session))
    assert ok is True
    assert "report.md" in msg
    interaction.user.send.assert_awaited_once()


def test_is_guide_stale_and_ensure_guide_fresh(isolated_env):
    meta_dir = Path(config.META_DIR)
    meta_dir.mkdir(parents=True, exist_ok=True)
    glossary = meta_dir / "entity_glossary.json"
    glossary.write_text("{}", encoding="utf-8")

    lib = ContextLibrary()
    assert is_guide_stale(lib) is True

    with patch(
        "pipeline.summarize.guide.route_with_retry",
        AsyncMock(return_value=MagicMock(content='{"guide_context": "Guide v1"}')),
    ) as mock_route:
        path, rebuilt = asyncio.run(ensure_guide_fresh(lib))
        assert rebuilt is True
        assert path.exists()
        assert mock_route.await_count == 1

        path2, rebuilt2 = asyncio.run(ensure_guide_fresh(lib))
        assert rebuilt2 is False
        assert path2 == path
        assert mock_route.await_count == 1

    future_ts = time.time() + 120
    os.utime(glossary, (future_ts, future_ts))
    assert is_guide_stale(lib) is True


def test_scoped_summarize_respects_tier_since_and_hybrid_cutoff(isolated_env):
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    ff_fmt.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    old_date = (now - timedelta(days=45)).strftime("%Y-%m-%d")
    recent_date = (now - timedelta(days=5)).strftime("%Y-%m-%d")
    very_old_date = (now - timedelta(days=120)).strftime("%Y-%m-%d")

    f_onr_old = ff_fmt / f"{old_date}_onr.txt"
    f_onr_recent = ff_fmt / f"{recent_date}_onr.txt"
    f_ec_old = ff_fmt / f"{old_date}_ec.txt"
    f_onr_very_old = ff_fmt / f"{very_old_date}_onr.txt"
    for p in (f_onr_old, f_onr_recent, f_ec_old, f_onr_very_old):
        p.write_text("Meeting transcript content. " * 300, encoding="utf-8")

    lib = ContextLibrary()
    with lib.batch():
        lib.add_or_update("fireflies:onr_old", title="ONR Old", date=old_date, source_type="meeting_transcript", category_tag="onr-meeting", source_path=str(f_onr_old), audience_tier="onr_dev")
        lib.add_or_update("fireflies:onr_recent", title="ONR Recent", date=recent_date, source_type="meeting_transcript", category_tag="onr-meeting", source_path=str(f_onr_recent), audience_tier="onr_dev")
        lib.add_or_update("fireflies:ec_old", title="EC Old", date=old_date, source_type="ec_transcript", category_tag="ec-meeting", source_path=str(f_ec_old), audience_tier="ec")
        lib.add_or_update("fireflies:onr_very_old", title="ONR Ancient", date=very_old_date, source_type="meeting_transcript", category_tag="onr-meeting", source_path=str(f_onr_very_old), audience_tier="onr_dev")

    since_90d = (now - timedelta(days=90)).strftime("%Y-%m-%d")
    total_stale, llm_stale = count_stale_summaries(lib, max_tier="onr_dev", since=since_90d, older_than_days=30, now=now)
    assert (total_stale, llm_stale) == (1, 1)

    scoped = get_stale_summary_entries(lib, max_tier="onr_dev", since=since_90d, older_than_days=30, now=now)
    assert [e.id for e in scoped] == ["fireflies:onr_old"]

    with patch(
        "pipeline.summarize.transcript.route_with_retry",
        AsyncMock(return_value=MagicMock(content='{"markdown_summary": "Scoped OK"}', model_used="mock", input_tokens=5, output_tokens=5)),
    ) as mock_route:
        count = asyncio.run(summarize_stale_transcripts(lib, max_tier="onr_dev", since=since_90d, older_than_days=30))

    assert count == 1
    assert mock_route.await_count == 1
    assert lib.get("fireflies:onr_old").summary_path is not None
    assert lib.get("fireflies:ec_old").summary_path is None
    assert lib.get("fireflies:onr_recent").summary_path is None
    assert lib.get("fireflies:onr_very_old").summary_path is None


def test_sync_manager_freshness_window_and_partial_failure(isolated_env):
    fresh_state = LibrarySyncState(last_full_sync_at=datetime.now(timezone.utc).isoformat())
    is_fresh, age = is_sync_fresh_state(fresh_state, max_age_minutes=20)
    assert is_fresh is True and age == 0

    with patch("pipeline.ingest.sync_manager.sync_recent_discord_months", AsyncMock(return_value=(2, []))) as m_disc, \
         patch("pipeline.ingest.sync_manager.sync_snapshots", AsyncMock(return_value=(1, 0, "ok"))), \
         patch("pipeline.ingest.sync_manager.sync_all_sources", return_value=(3, 1, "ok")), \
         patch.object(config, "FIREFLIES_API_KEY", None):
        state1, skipped1, _ = asyncio.run(run_full_library_sync(force=False, max_age_minutes=20))
        assert skipped1 is False
        assert state1.last_full_sync_at is not None
        assert m_disc.await_count == 1

        state2, skipped2, _ = asyncio.run(run_full_library_sync(force=False, max_age_minutes=20))
        assert skipped2 is True
        assert m_disc.await_count == 1

        state3, skipped3, _ = asyncio.run(run_full_library_sync(force=True, max_age_minutes=20))
        assert skipped3 is False
        assert m_disc.await_count == 2

    prev_full = state3.last_full_sync_at
    with patch("pipeline.ingest.sync_manager.sync_recent_discord_months", AsyncMock(return_value=(0, ["err"]))), \
         patch("pipeline.ingest.sync_manager.sync_snapshots", AsyncMock(return_value=(0, 0, "ok"))), \
         patch("pipeline.ingest.sync_manager.sync_all_sources", return_value=(0, 0, "ok")), \
         patch.object(config, "FIREFLIES_API_KEY", None):
        state4, skipped4, log4 = asyncio.run(run_full_library_sync(force=True, max_age_minutes=20))
        assert skipped4 is False
        assert "Discord error" in log4
        assert state4.last_full_sync_at == prev_full
        assert sync_status_store.get(SYNC_STATE_KEY).last_full_sync_at == prev_full
