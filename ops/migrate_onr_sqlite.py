#!/usr/bin/env python3
"""
Imports legacy ONR JSON files under state/researchbot/{onr_papers,onr_stats}
into state/researchbot/onr.db (SQLite WAL) and archives legacy JSON directories.
Dry-run by default; pass --apply to write. Stdlib only.
"""
import argparse
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def resolve_library_dir(cli_dir: str | None) -> Path:
    if cli_dir:
        return Path(os.path.expanduser(cli_dir)).resolve()
    env_path = PROJECT_ROOT / "secrets" / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("LIBRARY_BASE_DIR="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return Path(os.path.expanduser(val)).resolve()
    return Path(os.path.expanduser("~/Documents/onm-library")).resolve()


def _safe_move_dir(src: Path, dest: Path) -> None:
    if not src.exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = dest.parent / f"{dest.name}__{int(time.time())}"
    shutil.move(str(src), str(dest))


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate ONR JSON state files into SQLite state/researchbot/onr.db.")
    parser.add_argument("--library-dir", type=str, default=None, help="Override LIBRARY_BASE_DIR.")
    parser.add_argument("--apply", action="store_true", help="Execute migration and archive legacy JSON directories.")
    args = parser.parse_args()

    base = resolve_library_dir(args.library_dir)
    rb_dir = base / "state" / "researchbot"
    db_path = rb_dir / "onr.db"
    archive_dir = base / "archive" / "onr_legacy_json"
    cache_rb_dir = base / "cache" / "researchbot"

    papers_dir = rb_dir / "onr_papers"
    stats_dir = rb_dir / "onr_stats"

    paper_files = sorted(p for p in papers_dir.glob("*.json")) if papers_dir.exists() else []
    stat_files = sorted(p for p in stats_dir.glob("*.json")) if stats_dir.exists() else []

    print(f"Library Dir:      {base}")
    print(f"Target SQLite DB: {db_path}")
    print(f"Legacy Papers:    {len(paper_files)}")
    print(f"Legacy Stats:     {len(stat_files)}")
    print(f"Mode:             {'APPLY' if args.apply else 'DRY-RUN'}\n")

    if not args.apply:
        print("DRY-RUN ONLY — re-run with `--apply` to migrate into onr.db and archive legacy JSON files.")
        return

    rb_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS state_items (
                    namespace TEXT NOT NULL,
                    key TEXT NOT NULL,
                    data TEXT NOT NULL,
                    message_id INTEGER,
                    status TEXT,
                    PRIMARY KEY (namespace, key)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_state_msg ON state_items(namespace, message_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_state_status ON state_items(namespace, status)")

            imported_papers = 0
            for jp in paper_files:
                if jp.stem == "latest_paper":
                    cache_rb_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(jp, cache_rb_dir / "latest_paper.json")
                    continue
                obj = json.loads(jp.read_text(encoding="utf-8"))
                conn.execute(
                    """
                    INSERT OR IGNORE INTO state_items (namespace, key, data, message_id, status)
                    VALUES (?, ?, ?, NULL, NULL)
                    """,
                    ("onr_papers", jp.stem, json.dumps(obj)),
                )
                imported_papers += 1

            imported_stats = 0
            for jp in stat_files:
                if jp.stem == "latest_paper":
                    continue
                obj = json.loads(jp.read_text(encoding="utf-8"))
                conn.execute(
                    """
                    INSERT OR IGNORE INTO state_items (namespace, key, data, message_id, status)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    ("onr_stats", jp.stem, json.dumps(obj), obj.get("message_id"), obj.get("status")),
                )
                imported_stats += 1
    finally:
        conn.close()

    _safe_move_dir(papers_dir, archive_dir / "onr_papers")
    _safe_move_dir(stats_dir, archive_dir / "onr_stats")

    print(f"✅ Migrated {imported_papers} paper(s) and {imported_stats} stat tracker(s) into {db_path}.")
    print(f"   Archived legacy JSON directories to {archive_dir}.")


if __name__ == "__main__":
    main()
