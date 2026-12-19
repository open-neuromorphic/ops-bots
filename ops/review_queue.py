#!/usr/bin/env python3
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import config
from models.meta import (
    MetaLoadError,
    apply_review_decision,
    load_review_queue,
    load_threads_ledger,
    save_review_queue,
)


def clear_screen():
    os.system('cls' if os.name == 'nt' else 'clear')


def load_queue() -> list[dict]:
    return load_review_queue(Path(config.META_DIR) / "pending_review.json", strict=True)


def save_queue(queue: list[dict]):
    save_review_queue(Path(config.META_DIR) / "pending_review.json", queue)


def process_queue():
    meta_dir = Path(config.META_DIR)
    try:
        queue = load_queue()
    except MetaLoadError as e:
        print(f"❌ {e}\nFix meta/pending_review.json manually before continuing.")
        return

    if not queue:
        print("🎉 No pending ledger updates to review!")
        return

    try:
        ledger = load_threads_ledger(meta_dir / "threads_ledger.json", strict=True)
    except MetaLoadError as e:
        print(f"❌ {e}\nFix meta/threads_ledger.json manually before accepting updates.")
        return

    while queue:
        item = queue[0]
        clear_screen()
        print("======================================================")
        print("            PENDING LEDGER UPDATE REVIEW              ")
        print("======================================================")
        print(f"Thread ID:    {item.get('thread_id')}")
        print(f"New Status:   {item.get('status')}")
        print(f"Update Date:  {item.get('date')}")
        print(f"Source Run:   {item.get('source_run')}")
        print("-" * 54)
        print(f"Proposed History Note:\n> {item.get('history_note')}")
        print("======================================================")

        if item.get("thread_id") not in ledger:
            print("⚠️ WARNING: This Thread ID does not exist in the ledger yet.")
            print("Accepting this will require you to manually fill in its title/summary later.\n")

        print("[A]ccept  |  [R]eject  |  [S]kip  |  [Q]uit")
        choice = input("> ").strip().lower()

        if choice == "q":
            break
        action = {"a": "accept", "r": "reject", "s": "skip"}.get(choice)
        if not action:
            continue

        try:
            _, msg = apply_review_decision(meta_dir, action)
            print(msg)
            queue = load_queue()
            if action == "accept":
                ledger = load_threads_ledger(meta_dir / "threads_ledger.json", strict=True)
        except (MetaLoadError, ValueError) as e:
            print(f"❌ Could not apply decision: {e}")
            input("Press Enter to continue...")

    print("\nReview session complete. Returning to menu...")


if __name__ == "__main__":
    process_queue()
