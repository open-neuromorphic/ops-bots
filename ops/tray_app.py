import argparse
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from dotenv import load_dotenv
from PIL import Image, ImageDraw

import config
from core.manifest import BOTS
from ops.process_manager import ProcessSupervisor

system_packages = "/usr/lib/python3/dist-packages"
if os.path.exists(system_packages) and system_packages not in sys.path:
    sys.path.append(system_packages)

import gi

gi.require_version("Gtk", "3.0")
try:
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator3
except ValueError:
    gi.require_version("AppIndicator3", "0.1")
    from gi.repository import AppIndicator3
from gi.repository import GLib, Gtk

TRAY_PID_FILE = ".tray.pid"
DASHBOARD_PID_FILE = ".library_dashboard.pid"
DASHBOARD_LOG_FILE = "logs/library_dashboard.log"
CRASH_RESTART_MAX = 3
CRASH_RESTART_WINDOW_SECONDS = 300.0

LLAMA_SERVER_CMD = [
    os.path.expanduser(config.LLAMA_SERVER_BIN),
    "-m",
    os.path.expanduser(config.LLAMA_MODEL_PATH),
    "-ngl",
    "99",
    "-fa",
    "on",
    "--port",
    "8080",
    "-c",
    "120000",
    "-ctk",
    "q8_0",
    "-ctv",
    "q8_0",
    "--reasoning",
    "off",
]


class BotTrayApp:
    def __init__(self, autostart: bool = True):
        self.llama_process = None
        self.icon_dir = os.path.join(tempfile.gettempdir(), "onm_bot_icons")
        self._shutting_down = False
        self._should_be_running: set[str] = set()
        self._restart_timestamps: dict[str, list[float]] = {}
        self.autostart = autostart and os.getenv("ONM_TRAY_NO_AUTOSTART", "").lower() not in ("1", "true", "yes")

        load_dotenv(os.path.join("secrets", ".env"))
        os.makedirs("logs", exist_ok=True)

        self._write_tray_pid()
        self._setup_signals()
        self._generate_native_icons()

        self.indicator = AppIndicator3.Indicator.new(
            "onm_bot_tray",
            "bot_off_ai_off",
            AppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_icon_theme_path(self.icon_dir)
        self.indicator.set_title("ONM Bot")

        self.bot_menu_items = {}
        self.menu = Gtk.Menu()
        self._build_menu()
        self.indicator.set_menu(self.menu)

        threading.Thread(target=self._monitor_processes, daemon=True).start()
        if self.autostart:
            GLib.idle_add(self._autostart_on_boot)

    def _get_pid_file(self, bot_name: str) -> str:
        return f".{bot_name}.pid"

    def _has_bot_token(self, bot_name: str) -> bool:
        manifest = BOTS.get(bot_name)
        if not manifest:
            return False
        return bool(os.getenv(manifest.token_env) or os.getenv("DISCORD_BOT_TOKEN"))

    def _dashboard_url(self) -> str:
        return f"http://{config.LIBRARY_DASHBOARD_HOST}:{config.LIBRARY_DASHBOARD_PORT}/"

    def is_dashboard_running(self) -> bool:
        if os.path.exists(DASHBOARD_PID_FILE):
            try:
                with open(DASHBOARD_PID_FILE, "r", encoding="utf-8") as f:
                    pid = int(f.read().strip())
                return ProcessSupervisor.is_process_running(pid, expected_cmd="library_dashboard.py")
            except (OSError, ValueError):
                pass
        return False

    def open_library_dashboard(self, *args):
        url = self._dashboard_url()
        if not self.is_dashboard_running():
            venv_python = os.path.join(os.getcwd(), ".venv", "bin", "python3")
            if not os.path.exists(venv_python):
                venv_python = sys.executable
            env = os.environ.copy()
            env["PYTHONPATH"] = os.getcwd() + os.pathsep + env.get("PYTHONPATH", "")
            ProcessSupervisor.start_local_process(
                cmd=[
                    venv_python,
                    "ops/library_dashboard.py",
                    "--host",
                    config.LIBRARY_DASHBOARD_HOST,
                    "--port",
                    str(config.LIBRARY_DASHBOARD_PORT),
                ],
                pid_file=DASHBOARD_PID_FILE,
                log_file=DASHBOARD_LOG_FILE,
                env=env,
            )

            def _wait_and_open():
                health_url = f"{url}api/health"
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen(health_url, timeout=0.5) as resp:
                            if resp.status == 200:
                                break
                    except Exception:
                        time.sleep(0.15)
                webbrowser.open(url)
                bot_states = {key: self.is_bot_running(key) for key in BOTS}
                GLib.idle_add(self._update_ui_state, bot_states, self.is_ai_running(), self.is_dashboard_running())

            threading.Thread(target=_wait_and_open, daemon=True).start()
        else:
            webbrowser.open(url)

    def stop_library_dashboard(self, *args):
        ProcessSupervisor.stop_local_process(DASHBOARD_PID_FILE, expected_cmd="library_dashboard.py")
        bot_states = {key: self.is_bot_running(key) for key in BOTS}
        GLib.idle_add(self._update_ui_state, bot_states, self.is_ai_running(), False)

    def _autostart_on_boot(self):
        if not self._shutting_down:
            self.start_all_bots()
        return False

    def start_all_bots(self, *args):
        for bot_key, manifest in BOTS.items():
            if not self._has_bot_token(bot_key):
                print(f"Skipping autostart for {bot_key}: {manifest.token_env} not configured.")
                continue
            if not self.is_bot_running(bot_key):
                self.start_bot(bot_key)

    def stop_all_bots(self, *args):
        for bot_key in BOTS:
            self._should_be_running.discard(bot_key)

        if os.name == "nt":
            for bot_key in BOTS:
                self.stop_bot(bot_key)
            return

        targets: list[tuple[str, str, int, str]] = []
        for bot_key, manifest in BOTS.items():
            pid_file = self._get_pid_file(bot_key)
            if not os.path.exists(pid_file):
                continue
            try:
                with open(pid_file, "r", encoding="utf-8") as f:
                    pid = int(f.read().strip())
                if ProcessSupervisor.is_process_running(pid, expected_cmd=manifest.entrypoint):
                    os.kill(pid, signal.SIGTERM)
                    targets.append((bot_key, pid_file, pid, manifest.entrypoint))
                else:
                    os.remove(pid_file)
            except (OSError, ValueError):
                try:
                    os.remove(pid_file)
                except OSError:
                    pass

        deadline = time.monotonic() + 4.0
        while targets and time.monotonic() < deadline:
            still_running = []
            for bot_key, pid_file, pid, entry in targets:
                if ProcessSupervisor.is_process_running(pid, expected_cmd=entry):
                    still_running.append((bot_key, pid_file, pid, entry))
                elif os.path.exists(pid_file):
                    try:
                        os.remove(pid_file)
                    except OSError:
                        pass
            targets = still_running
            if targets:
                time.sleep(0.1)

        for _, pid_file, pid, entry in targets:
            if ProcessSupervisor.is_process_running(pid, expected_cmd=entry):
                try:
                    os.kill(pid, signal.SIGKILL)
                    ProcessSupervisor._reap_if_child(pid)
                except OSError:
                    pass
            if os.path.exists(pid_file):
                try:
                    os.remove(pid_file)
                except OSError:
                    pass

        bot_states = {key: self.is_bot_running(key) for key in BOTS}
        GLib.idle_add(self._update_ui_state, bot_states, self.is_ai_running())

    def _write_tray_pid(self):
        with open(TRAY_PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))

    def _setup_signals(self):
        signal.signal(signal.SIGINT, self.handle_exit_signal)
        signal.signal(signal.SIGTERM, self.handle_exit_signal)

    def handle_exit_signal(self, signum, frame):
        if self._shutting_down:
            return
        self._shutting_down = True
        GLib.idle_add(self._cleanup_and_exit)

    def _cleanup_and_exit(self):
        self._shutting_down = True
        self.stop_all_bots()
        self.stop_local_ai()
        self.stop_library_dashboard()

        if os.path.exists(TRAY_PID_FILE):
            try:
                os.remove(TRAY_PID_FILE)
            except OSError as e:
                print(f"Debug: Cleanup failed for {TRAY_PID_FILE}: {e}")
        Gtk.main_quit()
        return False

    def _generate_native_icons(self):
        os.makedirs(self.icon_dir, exist_ok=True)

        def render(bot_state: str, ai_on: bool, filename: str):
            size = 256
            image = Image.new("RGBA", (size, size), color=(0, 0, 0, 0))
            draw = ImageDraw.Draw(image)
            bot_colors = {"on": (67, 160, 71, 255), "warn": (251, 140, 0, 255), "off": (229, 57, 53, 255)}
            draw.chord([32, 32, 224, 224], 90, 270, fill=bot_colors[bot_state])
            ai_color = (33, 150, 243, 255) if ai_on else (158, 158, 158, 255)
            draw.chord([32, 32, 224, 224], 270, 90, fill=ai_color)
            out_path = os.path.join(self.icon_dir, f"{filename}.png")
            image.resize((64, 64), Image.Resampling.LANCZOS).save(out_path)

        for b_state in ("on", "warn", "off"):
            render(b_state, True, f"bot_{b_state}_ai_on")
            render(b_state, False, f"bot_{b_state}_ai_off")

    def open_log_terminal(self, log_file: str):
        log_path = os.path.abspath(log_file)
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        if not os.path.exists(log_path):
            open(log_path, "a", encoding="utf-8").close()

        if shutil.which("gnome-terminal"):
            subprocess.Popen(["gnome-terminal", "--", "tail", "-f", log_path])
        elif shutil.which("x-terminal-emulator"):
            subprocess.Popen(["x-terminal-emulator", "-e", f"tail -f {log_path}"])
        elif shutil.which("xterm"):
            subprocess.Popen(["xterm", "-e", f"tail -f {log_path}"])
        elif sys.platform == "darwin" and shutil.which("open"):
            subprocess.Popen(["open", "-a", "Terminal", log_path])
        else:
            print(f"Could not find a suitable terminal emulator to tail {log_path}")

    def _build_menu(self):
        for bot_key, manifest in BOTS.items():
            bot_item = Gtk.MenuItem(label=manifest.name)
            bot_submenu = Gtk.Menu()
            bot_item.set_submenu(bot_submenu)

            status_item = Gtk.MenuItem(label="Status: Stopped")
            status_item.set_sensitive(False)
            bot_submenu.append(status_item)

            start_item = Gtk.MenuItem(label="Start")
            start_item.connect("activate", lambda _, name=bot_key: self.start_bot(name))
            bot_submenu.append(start_item)

            stop_item = Gtk.MenuItem(label="Stop")
            stop_item.connect("activate", lambda _, name=bot_key: self.stop_bot(name))
            bot_submenu.append(stop_item)

            restart_item = Gtk.MenuItem(label="Restart")
            restart_item.connect("activate", lambda _, name=bot_key: self.restart_bot(name))
            bot_submenu.append(restart_item)

            bot_submenu.append(Gtk.SeparatorMenuItem())
            log_item = Gtk.MenuItem(label="View Logs")
            log_item.connect("activate", lambda _, log=manifest.log_file: self.open_log_terminal(log))
            bot_submenu.append(log_item)

            self.menu.append(bot_item)
            self.bot_menu_items[bot_key] = {
                "status": status_item, "start": start_item, "stop": stop_item, "restart": restart_item
            }

        self.menu.append(Gtk.SeparatorMenuItem())

        dash_item = Gtk.MenuItem(label="Library Dashboard")
        dash_submenu = Gtk.Menu()
        dash_item.set_submenu(dash_submenu)

        self.menu_dash_status = Gtk.MenuItem(label="Status: Stopped (On-Demand)")
        self.menu_dash_status.set_sensitive(False)
        dash_submenu.append(self.menu_dash_status)

        dash_open = Gtk.MenuItem(label="Open in Browser")
        dash_open.connect("activate", self.open_library_dashboard)
        dash_submenu.append(dash_open)

        self.menu_dash_stop = Gtk.MenuItem(label="Stop Server")
        self.menu_dash_stop.connect("activate", self.stop_library_dashboard)
        self.menu_dash_stop.set_sensitive(False)
        dash_submenu.append(self.menu_dash_stop)

        dash_submenu.append(Gtk.SeparatorMenuItem())
        dash_logs = Gtk.MenuItem(label="View Logs")
        dash_logs.connect("activate", lambda _: self.open_log_terminal(DASHBOARD_LOG_FILE))
        dash_submenu.append(dash_logs)
        self.menu.append(dash_item)

        ai_item = Gtk.MenuItem(label="Local AI Server")
        ai_submenu = Gtk.Menu()
        ai_item.set_submenu(ai_submenu)

        self.menu_ai_status = Gtk.MenuItem(label="Status: Offline")
        self.menu_ai_status.set_sensitive(False)
        ai_submenu.append(self.menu_ai_status)

        self.menu_ai_start = Gtk.MenuItem(label="Start")
        self.menu_ai_start.connect("activate", self.start_local_ai)
        ai_submenu.append(self.menu_ai_start)

        self.menu_ai_stop = Gtk.MenuItem(label="Stop")
        self.menu_ai_stop.connect("activate", self.stop_local_ai)
        ai_submenu.append(self.menu_ai_stop)

        ai_submenu.append(Gtk.SeparatorMenuItem())
        self.menu_ai_logs = Gtk.MenuItem(label="View Logs")
        self.menu_ai_logs.connect("activate", lambda _: self.open_log_terminal("logs/llama_server.log"))
        ai_submenu.append(self.menu_ai_logs)

        self.menu.append(ai_item)
        self.menu.append(Gtk.SeparatorMenuItem())

        item_open_dash = Gtk.MenuItem(label="Open Library & Summary Dashboard")
        item_open_dash.connect("activate", self.open_library_dashboard)
        self.menu.append(item_open_dash)

        item_start_all = Gtk.MenuItem(label="Start All Bots")
        item_start_all.connect("activate", self.start_all_bots)
        self.menu.append(item_start_all)

        item_stop_all = Gtk.MenuItem(label="Stop All Bots")
        item_stop_all.connect("activate", self.stop_all_bots)
        self.menu.append(item_stop_all)

        item_restart = Gtk.MenuItem(label="Restart Master Service (systemd)")
        item_restart.connect("activate", self.restart_entire_service)
        self.menu.append(item_restart)

        item_quit = Gtk.MenuItem(label="Exit & Quit")
        item_quit.connect("activate", lambda *_: self._cleanup_and_exit())
        self.menu.append(item_quit)

        self.menu.show_all()

    def check_and_supervise_once(self) -> tuple[dict[str, bool], bool]:
        bot_states = {key: self.is_bot_running(key) for key in BOTS}
        now = time.monotonic()
        for key in list(self._should_be_running):
            if bot_states.get(key) or self._shutting_down:
                continue
            recent = [t for t in self._restart_timestamps.get(key, []) if (now - t) < CRASH_RESTART_WINDOW_SECONDS]
            if len(recent) < CRASH_RESTART_MAX:
                recent.append(now)
                self._restart_timestamps[key] = recent
                print(f"⚠️ Bot '{key}' exited unexpectedly; auto-restarting ({len(recent)}/{CRASH_RESTART_MAX})...")
                self.start_bot(key)
                bot_states[key] = True
            else:
                self._restart_timestamps[key] = recent
                self._should_be_running.discard(key)
                print(
                    f"❌ Bot '{key}' hit crash-loop limit ({CRASH_RESTART_MAX} restarts in "
                    f"{int(CRASH_RESTART_WINDOW_SECONDS)}s); leaving stopped until restarted manually."
                )
        return bot_states, self.is_ai_running()

    def _monitor_processes(self):
        while not self._shutting_down:
            bot_states, ai_running = self.check_and_supervise_once()
            GLib.idle_add(self._update_ui_state, bot_states, ai_running, self.is_dashboard_running())
            time.sleep(3)

    def _update_ui_state(self, bot_states: dict, ai_running: bool, dashboard_running: bool | None = None):
        configured = [key for key in BOTS if self._has_bot_token(key)] or list(BOTS.keys())
        running_count = sum(1 for key in configured if bot_states.get(key))
        total_count = len(configured)

        if running_count == 0:
            bot_state_key, bot_str = "off", "ALL OFF"
        elif running_count < total_count:
            bot_state_key, bot_str = "warn", f"{running_count}/{total_count} BOTS!"
        else:
            bot_state_key, bot_str = "on", f"{running_count}/{total_count} BOTS"

        icon_name = f"bot_{bot_state_key}_ai_{'on' if ai_running else 'off'}"
        self.indicator.set_icon_full(icon_name, "ONM Bot")
        self.indicator.set_label(f"{bot_str} | {'AI' if ai_running else 'OFF'}", "ONM Bot")

        for bot_key, is_running in bot_states.items():
            items = self.bot_menu_items.get(bot_key)
            if not items:
                continue
            items["status"].set_label(f"Status: {'Running' if is_running else 'Stopped'}")
            items["start"].set_sensitive(not is_running)
            items["stop"].set_sensitive(is_running)

        self.menu_ai_status.set_label(f"Status: {'Online' if ai_running else 'Offline'}")
        self.menu_ai_start.set_sensitive(not ai_running)
        self.menu_ai_stop.set_sensitive(ai_running)

        dash_on = self.is_dashboard_running() if dashboard_running is None else dashboard_running
        self.menu_dash_status.set_label(f"Status: {'Online' if dash_on else 'Stopped (On-Demand)'}")
        self.menu_dash_stop.set_sensitive(dash_on)
        return False

    def start_bot(self, bot_name: str):
        self._should_be_running.add(bot_name)
        if self.is_bot_running(bot_name):
            return
        manifest = BOTS.get(bot_name)
        if not manifest:
            return

        venv_python = os.path.join(os.getcwd(), ".venv", "bin", "python3")
        if not os.path.exists(venv_python):
            venv_python = sys.executable
        env = os.environ.copy()
        env["PYTHONPATH"] = os.getcwd() + os.pathsep + env.get("PYTHONPATH", "")

        ProcessSupervisor.start_local_process(
            cmd=[venv_python, manifest.entrypoint],
            pid_file=self._get_pid_file(bot_name),
            log_file=manifest.log_file,
            env=env,
        )

        bot_states = {key: self.is_bot_running(key) for key in BOTS}
        bot_states[bot_name] = True
        GLib.idle_add(self._update_ui_state, bot_states, self.is_ai_running())

    def stop_bot(self, bot_name: str):
        self._should_be_running.discard(bot_name)
        manifest = BOTS.get(bot_name)
        ProcessSupervisor.stop_local_process(
            self._get_pid_file(bot_name),
            expected_cmd=manifest.entrypoint if manifest else None,
        )

        bot_states = {key: self.is_bot_running(key) for key in BOTS}
        bot_states[bot_name] = False
        GLib.idle_add(self._update_ui_state, bot_states, self.is_ai_running())

    def restart_bot(self, bot_name: str):
        self.stop_bot(bot_name)
        self.start_bot(bot_name)

    def start_local_ai(self, *args):
        if self.is_ai_running():
            return
        with open(os.path.join("logs", "llama_server.log"), "a", encoding="utf-8") as log_fh:
            self.llama_process = subprocess.Popen(LLAMA_SERVER_CMD, stdout=log_fh, stderr=subprocess.STDOUT)

        bot_states = {key: self.is_bot_running(key) for key in BOTS}
        GLib.idle_add(self._update_ui_state, bot_states, True)

    def stop_local_ai(self, *args):
        if self.llama_process:
            try:
                self.llama_process.terminate()
                self.llama_process.wait(timeout=5)
            except Exception as e:
                print(f"Debug: Graceful terminate failed, forcing kill: {e}")
                self.llama_process.kill()
            self.llama_process = None

        bot_states = {key: self.is_bot_running(key) for key in BOTS}
        GLib.idle_add(self._update_ui_state, bot_states, False)

    def restart_entire_service(self, *args):
        subprocess.Popen(["systemctl", "--user", "restart", "onm-bot.service"])

    def is_bot_running(self, bot_name: str) -> bool:
        pid_file = self._get_pid_file(bot_name)
        manifest = BOTS.get(bot_name)
        if os.path.exists(pid_file):
            try:
                with open(pid_file, "r", encoding="utf-8") as f:
                    pid = int(f.read().strip())
                return ProcessSupervisor.is_process_running(
                    pid,
                    expected_cmd=manifest.entrypoint if manifest else None,
                )
            except (OSError, ValueError):
                pass
        return False

    def is_ai_running(self) -> bool:
        return self.llama_process is not None and self.llama_process.poll() is None

    def run(self):
        Gtk.main()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="ONM Discord Bot Tray Controller")
    parser.add_argument(
        "--no-autostart",
        action="store_true",
        help="Open the tray icon without automatically starting all configured bots.",
    )
    args = parser.parse_args()

    if os.path.exists(TRAY_PID_FILE):
        try:
            with open(TRAY_PID_FILE, "r", encoding="utf-8") as f:
                old_pid = int(f.read().strip())
            if ProcessSupervisor.is_process_running(old_pid, expected_cmd="tray_app.py"):
                print(f"Tray app already running (PID: {old_pid}). Exiting.")
                sys.exit(0)
        except ValueError:
            pass

    app = BotTrayApp(autostart=not args.no_autostart)
    app.run()
