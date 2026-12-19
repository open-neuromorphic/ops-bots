import asyncio
import importlib
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import discord

import config
from cogs.context import ContextEngineCog
from cogs.menu_content_ops import CachedIssueList, handle_view_issue
from context_engine.library_index import ContextLibrary
from core.bot_factory import ONMBot
from generate_context import build_ai_directive
from models.github import GitHubIssue, GitHubUser
from models.requests import ContextBuildRequest
from services.github import FileWrite, push_draft_via_git
from utils.menu_framework import MenuSession


def test_push_draft_via_git_uses_ephemeral_extraheader_without_persisting_token(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "GITHUB_TOKEN_BOT", "ghp_supersecret1234567890")
    monkeypatch.setattr(config, "GITHUB_TOKEN", None)

    recorded_cmds = []

    def fake_run(cmd, cwd=None, check=False, capture_output=False, text=False, stderr=None, stdout=None):
        recorded_cmds.append(list(cmd))
        if cmd[:2] == ["git", "clone"]:
            Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
        if cmd[:2] == ["git", "status"]:
            return MagicMock(returncode=0, stdout="A  content/test/index.md\n", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("services.github.subprocess.run", side_effect=fake_run):
        asyncio.run(
            push_draft_via_git(
                "bot/issue-99",
                [FileWrite(path="content/test/index.md", content=b"hello")],
                "Add test",
                "open-neuromorphic",
                "open-neuromorphic.github.io",
                "bot-onm",
                "open-neuromorphic.github.io",
            )
        )

    remote_cmds = [c for c in recorded_cmds if len(c) >= 2 and c[1] == "remote"]
    assert remote_cmds
    assert all("ghp_supersecret" not in " ".join(c) for c in remote_cmds)
    assert any("https://github.com/bot-onm/open-neuromorphic.github.io.git" in c for c in remote_cmds)

    push_cmds = [c for c in recorded_cmds if "push" in c]
    assert len(push_cmds) == 1
    assert any(arg.startswith("http.https://github.com/.extraheader=AUTHORIZATION: basic ") for arg in push_cmds[0])


def test_context_cog_dm_handles_gzip_and_forbidden(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    ContextLibrary._instance = None
    bundle_path = tmp_path / "onm_context_ec_20261219.xml"
    bundle_path.write_text("<xml>bundle</xml>", encoding="utf-8")

    cog = ContextEngineCog(MagicMock())
    req = ContextBuildRequest(profile="full", max_tier="ec")
    inter = MagicMock()
    inter.user = MagicMock(name="alice")
    inter.user.name = "alice"
    inter.user.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "DMs closed"))
    inter.response.is_done.return_value = True
    inter.edit_original_response = AsyncMock()

    with patch("cogs.context.build_bundle", AsyncMock(return_value=("<xml>bundle</xml>", str(bundle_path), 16))), \
         patch("cogs.context.ProgressIndicator.update", AsyncMock()):
        asyncio.run(cog._background_build(inter, req, "dm"))

    final_msg = inter.edit_original_response.await_args.kwargs["content"]
    assert "couldn't DM you" in final_msg
    ContextLibrary._instance = None


def test_menu_content_ops_view_issue_defers_on_cache_miss(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "PROD_REPO_OWNER", "open-neuromorphic")
    monkeypatch.setattr(config, "PROD_REPO_NAME", "open-neuromorphic.github.io")

    session = MenuSession(
        session_id="miss01",
        bot_id="onm-content-ops",
        owner_id=1,
        data_context={"current_repo": "open-neuromorphic.github.io"},
    )
    inter = MagicMock()
    inter.type = discord.InteractionType.component
    inter.response.is_done.return_value = False
    inter.response.defer = AsyncMock()

    issue = GitHubIssue(
        number=42,
        title="Cache Miss Issue",
        state="open",
        body="Body",
        user=GitHubUser(login="alice"),
        html_url="https://github.com/open-neuromorphic/open-neuromorphic.github.io/issues/42",
    )
    with patch("cogs.menu_content_ops.fetch_with_cache", AsyncMock(return_value=CachedIssueList(issues=[issue]))), \
         patch("cogs.menu_content_ops.update_menu_message", AsyncMock()):
        asyncio.run(handle_view_issue(inter, session, "42"))

    inter.response.defer.assert_awaited_once()


def test_onm_bot_close_closes_shared_http_session():
    bot = ONMBot(initial_extensions=[])
    with patch("core.bot_factory.close_session", AsyncMock()) as mock_close, \
         patch("discord.ext.commands.Bot.close", AsyncMock()) as mock_super:
        asyncio.run(bot.close())
    mock_close.assert_awaited_once()
    mock_super.assert_awaited_once()


def test_tray_app_degraded_indicator_and_crash_loop_capped_autorestart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN_SCRIBE", "tok-s")
    monkeypatch.setenv("DISCORD_TOKEN_CONTENT_OPS", "tok-c")
    monkeypatch.setenv("DISCORD_TOKEN_RESEARCH", "tok-r")

    fake_gi = MagicMock()
    fake_repo = MagicMock()
    fake_repo.Gtk = MagicMock()
    fake_repo.GLib = MagicMock()
    fake_repo.AyatanaAppIndicator3 = MagicMock()

    with patch.dict(sys.modules, {"gi": fake_gi, "gi.repository": fake_repo}):
        import ops.tray_app as tray_mod
        importlib.reload(tray_mod)

        with patch.object(tray_mod.threading, "Thread"), \
             patch.object(tray_mod.ProcessSupervisor, "start_local_process", return_value=2001) as mock_start, \
             patch.object(tray_mod.ProcessSupervisor, "is_process_running", return_value=False):
            app = tray_mod.BotTrayApp(autostart=False)

            # Degraded state (2/3 running) shows warn icon and explicit count
            app._update_ui_state({"onm-scribe": True, "onm-content-ops": True, "onm-research": False}, ai_running=False)
            app.indicator.set_icon_full.assert_called_with("bot_warn_ai_off", "ONM Bot")
            app.indicator.set_label.assert_called_with("2/3 BOTS! | OFF", "ONM Bot")

            # Unexpected exit auto-restarts up to CRASH_RESTART_MAX times then stops trying
            app._should_be_running.add("onm-research")
            for _ in range(tray_mod.CRASH_RESTART_MAX + 2):
                app.check_and_supervise_once()

            assert mock_start.call_count == tray_mod.CRASH_RESTART_MAX
            assert "onm-research" not in app._should_be_running


def test_hygiene_config_requirements_and_directive():
    cfg = json.loads(Path("bot_config.json").read_text(encoding="utf-8"))
    assert "social_publishing" in cfg
    reqs = [line.strip() for line in Path("requirements.txt").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert not any(r.startswith("config~=") or r.startswith("config==") for r in reqs)
    directive = build_ai_directive()
    assert "TaskType.STRONG" in directive
