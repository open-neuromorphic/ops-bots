import logging
import os
import signal
import subprocess
import time
from pathlib import Path

logger = logging.getLogger(__name__)


class ProcessSupervisor:
    @staticmethod
    def _reap_if_child(pid: int) -> bool:
        """Returns True if pid is a direct child that has already exited and been reaped."""
        if os.name == "nt":
            return False
        try:
            waited_pid, _ = os.waitpid(pid, os.WNOHANG)
            return waited_pid == pid
        except ChildProcessError:
            return False
        except OSError:
            return False

    @staticmethod
    def _is_linux_zombie(pid: int) -> bool:
        stat_path = Path(f"/proc/{pid}/stat")
        if not stat_path.exists():
            return False
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="ignore")
            rparen = raw.rfind(")")
            if rparen != -1:
                after = raw[rparen + 2:].lstrip()
                return after.startswith("Z")
        except OSError:
            pass
        return False

    @staticmethod
    def _matches_cmdline(pid: int, expected_cmd: str | None) -> bool:
        if not expected_cmd:
            return True
        cmdline_path = Path(f"/proc/{pid}/cmdline")
        if not cmdline_path.exists():
            return True
        try:
            raw = cmdline_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
            return expected_cmd in raw
        except OSError:
            return True

    @classmethod
    def is_process_running(cls, pid: int, expected_cmd: str | None = None) -> bool:
        """Checks if a local PID is actively running (excluding zombies and mismatched reused PIDs)."""
        if pid <= 0:
            return False
        if cls._reap_if_child(pid):
            return False
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        if cls._is_linux_zombie(pid):
            return False
        if not cls._matches_cmdline(pid, expected_cmd):
            return False
        return True

    @staticmethod
    def is_systemd_available() -> bool:
        """Detects if systemd user services are available."""
        if os.name == "nt":
            return False
        try:
            subprocess.run(
                ["systemctl", "--user", "is-system-running"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except FileNotFoundError:
            return False

    @staticmethod
    def get_systemd_service_status(service_name: str) -> bool:
        """Returns True if the systemd service is actively running."""
        if not ProcessSupervisor.is_systemd_available():
            return False
        res = subprocess.run(["systemctl", "--user", "is-active", service_name], capture_output=True, text=True)
        return res.stdout.strip() == "active"

    @staticmethod
    def restart_systemd_service(service_name: str):
        subprocess.run(["systemctl", "--user", "restart", service_name])

    @staticmethod
    def stop_systemd_service(service_name: str):
        subprocess.run(["systemctl", "--user", "stop", service_name])

    @classmethod
    def start_local_process(cls, cmd: list, pid_file: str, log_file: str = None, env: dict = None) -> int:
        """Starts a process locally, redirects output, and writes its PID to a file."""
        out_fh = None
        if log_file:
            os.makedirs(os.path.dirname(log_file) or ".", exist_ok=True)
            out_fh = open(log_file, "a", encoding="utf-8")
            stdout_target = out_fh
            stderr_target = subprocess.STDOUT
        else:
            stdout_target = subprocess.DEVNULL
            stderr_target = subprocess.DEVNULL

        try:
            proc = subprocess.Popen(cmd, stdout=stdout_target, stderr=stderr_target, env=env)
        finally:
            if out_fh is not None:
                out_fh.close()

        with open(pid_file, "w", encoding="utf-8") as f:
            f.write(str(proc.pid))
        return proc.pid

    @classmethod
    def stop_local_process(cls, pid_file: str, expected_cmd: str | None = None, timeout: float = 5.0) -> bool:
        """Stops a process defined by a PID file, waits for clean exit, and removes the PID file."""
        if not os.path.exists(pid_file):
            return False
        try:
            with open(pid_file, "r", encoding="utf-8") as f:
                pid = int(f.read().strip())

            if cls.is_process_running(pid, expected_cmd=expected_cmd):
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    os.kill(pid, signal.SIGTERM)
                    deadline = time.monotonic() + max(0.1, timeout)
                    while time.monotonic() < deadline:
                        if not cls.is_process_running(pid, expected_cmd=expected_cmd):
                            break
                        time.sleep(0.1)
                    else:
                        try:
                            os.kill(pid, signal.SIGKILL)
                            cls._reap_if_child(pid)
                        except OSError:
                            pass

            if os.path.exists(pid_file):
                os.remove(pid_file)
            return True
        except (OSError, ValueError) as e:
            logger.debug(f"Failed to cleanly stop process from {pid_file}: {e}")
            try:
                os.remove(pid_file)
            except OSError:
                pass
            return False
