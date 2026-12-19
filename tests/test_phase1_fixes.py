import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import pytest

import config
from cogs.menu_content_ops import (
    CachedIssueList,
    handle_approve_draft,
    handle_generate_draft,
    handle_view_issue,
)
from context_engine.builder import build_bundle
from context_engine.library_index import ContextLibrary
from models.github import GitHubIssue, GitHubUser
from models.requests import ContextBuildRequest
from ops.sync_sources import sync_all_sources
from pipeline.ingest.discord_history import sync_recent_discord_months
from pipeline.pr_automation.fetch_issue import IssueContext
from pipeline.pr_automation.generate_content import ContentDraft, generate_draft
from pipeline.summarize.transcript import summarize_stale_transcripts
from services.cache import is_summary_stale
from services.github import FileWrite, push_draft_via_git
from utils.menu_framework import MenuSession, render_screen
from utils.time_utils import parse_since_utc


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCES_DIR", str(tmp_path / "sources"))
    monkeypatch.setattr(config, "EC_MEETINGS_DIR", str(tmp_path / "sources" / "ec_meetings"))
    monkeypatch.setattr(config, "FATHOM_RAW_DIR", str(tmp_path / "sources" / "fathom" / "raw"))
    monkeypatch.setattr(config, "FATHOM_FMT_DIR", str(tmp_path / "sources" / "fathom" / "formatted"))
    monkeypatch.setattr(config, "FIREFLIES_DIR", str(tmp_path / "sources" / "fireflies"))
    monkeypatch.setattr(config, "FIREFLIES_RAW_DIR", str(tmp_path / "sources" / "fireflies" / "raw"))
    monkeypatch.setattr(config, "FIREFLIES_FMT_DIR", str(tmp_path / "sources" / "fireflies" / "formatted"))
    monkeypatch.setattr(config, "FIREFLIES_BLANKS_DIR", str(tmp_path / "sources" / "fireflies" / "blanks"))
    monkeypatch.setattr(config, "ONR_TRANSCRIPTS_DIR", str(tmp_path / "sources" / "onr_transcripts"))
    monkeypatch.setattr(config, "DRAFTS_RESEARCH_TRANSCRIPTS_DIR", str(tmp_path / "drafts" / "research" / "transcripts"))
    monkeypatch.setattr(config, "DISCORD_LOGS_DIR", str(tmp_path / "sources" / "discord"))
    monkeypatch.setattr(config, "GITHUB_DATA_DIR", str(tmp_path / "sources" / "github"))
    monkeypatch.setattr(config, "ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(config, "SUMMARIES_DIR", str(tmp_path / "artifacts" / "summaries"))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))

    ContextLibrary._instance = None
    yield tmp_path
    ContextLibrary._instance = None


def test_summary_staleness_survives_sync_sources(isolated_env):
    disc_dir = Path(config.DISCORD_LOGS_DIR) / "leadership"
    disc_dir.mkdir(parents=True, exist_ok=True)
    log_path = disc_dir / "2026-09.txt"
    log_path.write_text("Initial September conversation\n" * 300, encoding="utf-8")

    sync_all_sources()
    lib = ContextLibrary()

    with patch("pipeline.summarize.transcript.route_with_retry", AsyncMock(return_value=MagicMock(
        content='{"markdown_summary": "Summary v1"}', model_used="mock", input_tokens=10, output_tokens=5
    ))):
        assert asyncio.run(summarize_stale_transcripts(lib)) == 1

    entry = lib.get("discord:leadership:2026-09")
    assert entry.summary_source_hash == entry.content_hash
    assert is_summary_stale(entry, log_path) is False

    log_path.write_text("Updated September conversation with late messages\n" * 300, encoding="utf-8")
    sync_all_sources()

    entry_after_sync = lib.get("discord:leadership:2026-09")
    assert entry_after_sync.content_hash != entry_after_sync.summary_source_hash
    assert is_summary_stale(entry_after_sync, log_path) is True

    with patch("pipeline.summarize.transcript.route_with_retry", AsyncMock(return_value=MagicMock(
        content='{"markdown_summary": "Summary v2"}', model_used="mock", input_tokens=12, output_tokens=6
    ))):
        assert asyncio.run(summarize_stale_transcripts(lib)) == 1

    entry_v2 = lib.get("discord:leadership:2026-09")
    assert entry_v2.summary_source_hash == entry_v2.content_hash
    assert is_summary_stale(entry_v2, log_path) is False


def test_legacy_entry_without_summary_source_hash_uses_mtime_fallback(isolated_env):
    disc_dir = Path(config.DISCORD_LOGS_DIR) / "leadership"
    summaries_dir = Path(config.SUMMARIES_DIR)
    disc_dir.mkdir(parents=True, exist_ok=True)
    summaries_dir.mkdir(parents=True, exist_ok=True)

    log_path = disc_dir / "2026-08.txt"
    sum_path = summaries_dir / "summary_discord_leadership_2026-08.md"
    log_path.write_text("Updated August log", encoding="utf-8")
    sum_path.write_text("Old summary", encoding="utf-8")
    os.utime(sum_path, (1000, 1000))
    os.utime(log_path, (2000, 2000))

    sync_all_sources()
    lib = ContextLibrary()
    lib.add_or_update("discord:leadership:2026-08", summary_path=str(sum_path))
    assert is_summary_stale(lib.get("discord:leadership:2026-08"), log_path) is True

    os.utime(sum_path, (3000, 3000))
    assert is_summary_stale(lib.get("discord:leadership:2026-08"), log_path) is False


def test_sync_recent_discord_months_heals_unfinalized_prior_months(isolated_env, monkeypatch):
    monkeypatch.setattr(config, "DISCORD_CHANNELS", [
        config.DiscordChannelSource(key="leadership", channel_id=1, channel_name="leadership", category_tag="leadership", audience_tier="ec")
    ])
    chan_dir = Path(config.DISCORD_LOGS_DIR) / "leadership"
    chan_dir.mkdir(parents=True, exist_ok=True)

    oct_file = chan_dir / "2026-10.txt"
    sep_file = chan_dir / "2026-09.txt"
    oct_file.write_text("partial oct", encoding="utf-8")
    sep_file.write_text("finalized sep", encoding="utf-8")

    os.utime(oct_file, (datetime(2026, 10, 16, 15, 0, tzinfo=timezone.utc).timestamp(),) * 2)
    os.utime(sep_file, (datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc).timestamp(),) * 2)

    fetched = []

    async def fake_fetch(channel_key, month_str, force_refresh=False, bot_client=None):
        fetched.append((channel_key, month_str))
        p = chan_dir / f"{month_str}.txt"
        p.write_text(f"refreshed {month_str}", encoding="utf-8")
        return p

    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    with patch("pipeline.ingest.discord_history.fetch_monthly_channel_history", side_effect=fake_fetch):
        count, errs = asyncio.run(sync_recent_discord_months(lookback_months=6, now=now))

    assert not errs
    assert count == 3
    assert [m for _, m in fetched] == ["2026-12", "2026-11", "2026-10"]


def test_parse_since_utc_and_bundle_build_with_relative_and_date_since(isolated_env, monkeypatch):
    ref = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    assert parse_since_utc("30d", now=ref) == datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)
    assert parse_since_utc("2026-11-01", now=ref) == datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        parse_since_utc("yesterdayish", now=ref)

    monkeypatch.setattr(config, "GITHUB_REPOS", [
        config.GitHubRepoSource(key="comms", owner="open-neuromorphic", repo="communications", modes=("activity",), audience_tier="public")
    ])
    lib = ContextLibrary()
    req = ContextBuildRequest(profile="full", since="30d", max_tier="ec")

    candidates_since = {(datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")}
    with patch("context_engine.builder.search_issues", AsyncMock(return_value=[])), \
         patch("context_engine.sources.github_source.fetch_activity", AsyncMock(return_value=MagicMock(xml_content="<activity />"))) as mock_act:
        bundle_str, _, _ = asyncio.run(build_bundle(req, "@tester", lib))
    candidates_since.add((datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d"))

    assert any(f"<since>{d}</since>" in bundle_str for d in candidates_since)
    mock_act.assert_awaited_once()
    assert mock_act.await_args.kwargs["days_closed"] == 30


def test_menu_content_ops_custom_id_under_100_and_repo_guard(isolated_env, monkeypatch):
    monkeypatch.setattr(config, "PROD_REPO_OWNER", "open-neuromorphic")
    monkeypatch.setattr(config, "PROD_REPO_NAME", "open-neuromorphic.github.io")
    long_draft_id = "open-neuromorphic-open-neuromorphic.github.io-504_20261214123456"
    draft_payload = {
        "issue_ref": "open-neuromorphic-open-neuromorphic.github.io-504",
        "target_path": "content/neuromorphic-computing/software/tool/index.md",
        "content": "---\ntitle: Tool\n---",
        "branch_name": "bot/issue-504",
        "pr_title": "Add Tool",
        "pr_body": "Fixes #504",
        "generated_at": "20261214123456",
        "model_used": "mock",
    }
    pr_dir = Path(config.CACHE_DIR) / "pr_drafts"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / f"{long_draft_id}.json").write_text(json.dumps(draft_payload), encoding="utf-8")

    issues_cache = CachedIssueList(issues=[
        GitHubIssue(number=504, title="New Tool", state="open", body="desc", user=GitHubUser(login="alice"), html_url="https://example.com/504")
    ])
    menu_dir = Path(config.CACHE_DIR) / "menu_data"
    menu_dir.mkdir(parents=True, exist_ok=True)
    (menu_dir / "issues_open-neuromorphic.github.io.json").write_text(issues_cache.model_dump_json(), encoding="utf-8")
    (menu_dir / "issues_communications.json").write_text(issues_cache.model_dump_json(), encoding="utf-8")

    async def _run():
        session = MenuSession(
            session_id="abcd1234",
            bot_id="onm-content-ops",
            owner_id=1,
            data_context={"current_repo": "open-neuromorphic.github.io"},
        )
        interaction = MagicMock()
        interaction.type = discord.InteractionType.component
        interaction.response.is_done.return_value = False
        interaction.response.edit_message = AsyncMock()
        interaction.response.send_message = AsyncMock()
        interaction.followup.send = AsyncMock()
        interaction.edit_original_response = AsyncMock()

        with patch("cogs.menu_content_ops.update_menu_message", AsyncMock()) as mock_update:
            await handle_view_issue(interaction, session, "504")

        spec = mock_update.await_args.args[1]
        view = render_screen(session, spec)
        for item in view.children:
            if getattr(item, "custom_id", None):
                assert len(item.custom_id) <= 100
        assert session.data_context["draft_map"]["504"] == long_draft_id

        draft_obj = ContentDraft.model_validate(draft_payload)
        with patch("cogs.menu_content_ops.run_publish_draft", AsyncMock(return_value=(draft_obj, "🎉 PR Created"))) as mock_pub, \
             patch("cogs.menu_content_ops.update_menu_message", AsyncMock()):
            await handle_approve_draft(interaction, session, "504")

        mock_pub.assert_awaited_once_with(long_draft_id)
        interaction.response.send_message.assert_not_called()
        interaction.followup.send.assert_not_called()

        comms_session = MenuSession(
            session_id="efgh5678",
            bot_id="onm-content-ops",
            owner_id=1,
            data_context={"current_repo": "communications"},
        )
        with patch("cogs.menu_content_ops.update_menu_message", AsyncMock()) as mock_comms_update:
            await handle_generate_draft(interaction, comms_session, "504")

        interaction.response.send_message.assert_not_called()
        assert "only supported for" in mock_comms_update.await_args.args[1].content

    asyncio.run(_run())


def test_pr_generate_rejects_image_path_traversal_and_isolates_worktree(isolated_env, monkeypatch):
    issue = IssueContext(
        owner="open-neuromorphic",
        repo="open-neuromorphic.github.io",
        number=504,
        title="Tool",
        body="Logo: ![logo](https://example.com/logo.png)",
        author="alice",
        labels=[],
        comments=[],
    )
    evil_llm_json = json.dumps({
        "target_path": "content/neuromorphic-computing/software/tool/index.md",
        "pr_title": "Add Tool",
        "pr_body": "Fixes #504",
        "image_decisions": [{
            "candidate_id": "img_1",
            "role": "logo_primary",
            "confidence": "high",
            "reasoning": "clear logo",
            "target_path": "../../.github/workflows/pwn.yml",
        }],
        "markdown_content": "---\ntitle: Tool\n---",
    })

    with patch("pipeline.pr_automation.generate_content.download_image", AsyncMock(return_value=(b"PNGDATA", "image/png"))), \
         patch("pipeline.pr_automation.generate_content.verify_image_bytes", return_value=None), \
         patch("pipeline.pr_automation.generate_content.build_prompt_context", AsyncMock(return_value="ctx")), \
         patch("pipeline.pr_automation.generate_content.route_with_retry", AsyncMock(return_value=MagicMock(content=evil_llm_json, model_used="mock"))):
        with pytest.raises(ValueError, match="Security Alert"):
            asyncio.run(generate_draft(issue))

    monkeypatch.setattr(config, "GITHUB_TOKEN_BOT", "tok")
    captured_cwds = []

    def fake_run(cmd, cwd=None, check=False, capture_output=False, text=False, stderr=None, stdout=None):
        if cmd[:2] == ["git", "clone"]:
            Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
        if cwd:
            captured_cwds.append(Path(cwd))
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("services.github.subprocess.run", side_effect=fake_run):
        asyncio.run(push_draft_via_git(
            "bot/issue-504",
            [FileWrite(path="content/test/index.md", content=b"hi")],
            "commit",
            "open-neuromorphic",
            "open-neuromorphic.github.io",
            "bot-onm",
            "open-neuromorphic.github.io",
        ))

    expected_worktree = Path(config.CACHE_DIR) / "pr_worktrees" / "open-neuromorphic_open-neuromorphic.github.io"
    assert expected_worktree in captured_cwds
    assert not (Path(config.GITHUB_DATA_DIR) / "repos" / "open-neuromorphic_open-neuromorphic.github.io").exists()
