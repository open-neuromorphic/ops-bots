import os
import sys
import subprocess
import time
from datetime import datetime

from core.manifest import BOTS
from ops.process_manager import ProcessSupervisor


def clear_screen():
    os.system('cls' if os.name == 'nt' else 'clear')


def _is_pid_file_running(pid_file: str) -> bool:
    if not os.path.exists(pid_file):
        return False
    try:
        with open(pid_file, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
        return ProcessSupervisor.is_process_running(pid)
    except (OSError, ValueError):
        return False


def launch_all_services():
    print("\nStarting Master Service Framework via ops/restart.py...")
    subprocess.run([sys.executable, "ops/restart.py"])


def stop_all_services():
    print("\nStopping active services...")
    if ProcessSupervisor.is_systemd_available():
        ProcessSupervisor.stop_systemd_service("onm-bot.service")
    else:
        for bot_name in BOTS:
            ProcessSupervisor.stop_local_process(f".{bot_name}.pid")
        ProcessSupervisor.stop_local_process(".library_dashboard.pid", expected_cmd="library_dashboard.py")
        ProcessSupervisor.stop_local_process(".tray.pid")
    print("Services stopped successfully.")


def run_script(script_path: str, *args):
    print(f"\nExecuting {script_path}...")
    cmd = [sys.executable, script_path] + list(args)
    env = os.environ.copy()
    env["PYTHONPATH"] = os.getcwd() + os.pathsep + env.get("PYTHONPATH", "")
    subprocess.run(cmd, env=env)


def run_monthly_digest():
    print("======================================================")
    print("           MONTHLY EVENT DIGEST PIPELINE              ")
    print("======================================================")
    default_month = datetime.now().strftime("%Y-%m")
    source = input("Source Key [default: ec_transcript]: ").strip() or "ec_transcript"
    month = input(f"Month to Digest (YYYY-MM) [default: {default_month}]: ").strip() or default_month
    run_script("ops/run_monthly_digest.py", f"--source={source}", f"--month={month}")


MENU_OPTIONS = [
    ("Launch / Restart Master Service Framework", launch_all_services),
    ("Stop All Active Services", stop_all_services),
    ("Open Local Library & Summary Upgrade Dashboard", lambda: run_script("ops/library_dashboard.py", "--open")),
    ("Compile Bot Source Code Context Bundle for AI", lambda: run_script("generate_context.py")),
    ("Unified Sync of Local Sources to Library schema", lambda: run_script("ops/sync_sources.py")),
    ("Sync GitHub Snapshot Docs to Library", lambda: run_script("ops/sync_snapshot_docs.py")),
    ("Summarize Stale Transcripts (LLM Pipeline)", lambda: run_script("ops/summarize_transcripts.py")),
    ("Run Monthly Event Digest Pipeline", run_monthly_digest),
    ("Review AI Proposed Ledger Updates", lambda: run_script("ops/review_queue.py")),
    ("Build Global AI Context Guide (LLM Pipeline)", lambda: run_script("ops/build_guide.py")),
]


def display_menu():
    clear_screen()
    systemd_active = ProcessSupervisor.is_systemd_available()
    service_running = (
        ProcessSupervisor.get_systemd_service_status("onm-bot.service")
        if systemd_active
        else _is_pid_file_running(".tray.pid")
    )
    active_bots = [name for name in BOTS if _is_pid_file_running(f".{name}.pid")]
    bots_status = ", ".join(active_bots) if active_bots else "NONE"

    print("======================================================")
    print("            ONM SYSTEM CENTRAL CONTROL MENU           ")
    print("======================================================")
    print("  System Status:")
    print(f"    - Running Environment: [{'systemd --user' if systemd_active else 'Legacy PID Tracker'}]")
    print(f"    - Master Service Active: [{'YES' if service_running else 'NO'}]")
    print(f"    - Active Discord Bots:   [{bots_status}]")
    print("------------------------------------------------------")
    for idx, (label, _) in enumerate(MENU_OPTIONS, 1):
        print(f"{idx:>3}. {label}")
    print("\n  0. Exit Control Panel")
    print("------------------------------------------------------")


def main():
    while True:
        display_menu()
        choice = input(f"Select an option (0-{len(MENU_OPTIONS)}): ").strip()

        if choice == "0":
            print("Exiting controller. Background services remain active if running.")
            sys.exit(0)

        if choice.isdigit() and 1 <= int(choice) <= len(MENU_OPTIONS):
            clear_screen()
            action_fn = MENU_OPTIONS[int(choice) - 1][1]
            action_fn()
            input("\nPress Enter to return to the main menu...")
        else:
            print("\nInvalid selection. Try again.")
            time.sleep(1.5)


if __name__ == "__main__":
    main()
