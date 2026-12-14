import signal
import sys
from unittest.mock import MagicMock, call, patch

from core.manifest import BOTS
from generate_context import build_ai_directive
from ops.process_manager import ProcessSupervisor


def test_generate_context_includes_subshell_pipefail_guard():
    directive = build_ai_directive()
    assert "set -euo pipefail" in directive
    assert "never** emit bare top-level" in directive
    assert "subshell" in directive.lower()


def test_process_supervisor_stale_pid_cmdline_and_stop(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pid_file = tmp_path / ".onm-scribe.pid"
    pid_file.write_text("424242", encoding="utf-8")

    # Mismatched cmdline means stale PID file after reboot: should NOT report running or send SIGTERM
    with patch.object(ProcessSupervisor, "_reap_if_child", return_value=False), \
         patch("ops.process_manager.os.kill") as mock_kill, \
         patch.object(ProcessSupervisor, "_is_linux_zombie", return_value=False), \
         patch.object(ProcessSupervisor, "_matches_cmdline", return_value=False):
        assert ProcessSupervisor.is_process_running(424242, expected_cmd="run_onm_scribe.py") is False
        assert ProcessSupervisor.stop_local_process(str(pid_file), expected_cmd="run_onm_scribe.py") is True
        assert mock_kill.call_args_list == [call(424242, 0), call(424242, 0)]
        assert not pid_file.exists()

    # Matching cmdline: should send SIGTERM and wait cleanly until process exits
    pid_file.write_text("525252", encoding="utf-8")
    running_checks = iter([True, True, False])
    with patch.object(ProcessSupervisor, "is_process_running", side_effect=lambda *a, **kw: next(running_checks, False)), \
         patch("ops.process_manager.os.kill") as mock_kill, \
         patch("ops.process_manager.time.sleep"):
        assert ProcessSupervisor.stop_local_process(str(pid_file), expected_cmd="run_onm_scribe.py", timeout=1.0) is True
        mock_kill.assert_called_once_with(525252, signal.SIGTERM)
        assert not pid_file.exists()


def test_tray_app_autostarts_configured_bots_on_boot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ONM_TRAY_NO_AUTOSTART", raising=False)
    monkeypatch.setenv("DISCORD_TOKEN_SCRIBE", "tok-scribe")
    monkeypatch.setenv("DISCORD_TOKEN_CONTENT_OPS", "tok-ops")
    monkeypatch.delenv("DISCORD_TOKEN_RESEARCH", raising=False)
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)

    fake_gi = MagicMock()
    fake_gtk = MagicMock()
    fake_appind = MagicMock()
    fake_glib = MagicMock()
    scheduled_callbacks = []
    fake_glib.idle_add.side_effect = lambda fn, *a: scheduled_callbacks.append((fn, a))

    fake_repo = MagicMock()
    fake_repo.Gtk = fake_gtk
    fake_repo.GLib = fake_glib
    fake_repo.AyatanaAppIndicator3 = fake_appind

    with patch.dict(sys.modules, {"gi": fake_gi, "gi.repository": fake_repo}):
        import importlib
        import ops.tray_app as tray_mod
        importlib.reload(tray_mod)

        with patch.object(tray_mod.threading, "Thread"), \
             patch.object(tray_mod.ProcessSupervisor, "start_local_process", return_value=1001) as mock_start, \
             patch.object(tray_mod.ProcessSupervisor, "is_process_running", return_value=False):
            app = tray_mod.BotTrayApp(autostart=True)
            boot_cbs = [fn for fn, _ in scheduled_callbacks if fn == app._autostart_on_boot]
            assert len(boot_cbs) == 1
            boot_cbs[0]()

            started_cmds = [call_item.kwargs["cmd"][-1] for call_item in mock_start.call_args_list]
            assert BOTS["onm-scribe"].entrypoint in started_cmds
            assert BOTS["onm-content-ops"].entrypoint in started_cmds
            assert BOTS["onm-research"].entrypoint not in started_cmds

            mock_start.reset_mock()
            scheduled_callbacks.clear()
            app_no_auto = tray_mod.BotTrayApp(autostart=False)
            assert not any(fn == app_no_auto._autostart_on_boot for fn, _ in scheduled_callbacks)
            mock_start.assert_not_called()
