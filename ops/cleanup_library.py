#!/usr/bin/env python3
"""
Deterministic Phase 2 cleanup & reconciliation script for ~/Documents/onm-library.
Dry-run by default; pass --apply to mutate files and library.json.
Uses Python 3 stdlib only.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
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


def load_bot_config() -> dict:
    cfg_path = PROJECT_ROOT / "bot_config.json"
    if not cfg_path.exists():
        return {}
    try:
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def sentence_char_count(data: dict) -> int:
    sentences = data.get("sentences") or []
    return sum(len((s.get("text") or "").strip()) for s in sentences if isinstance(s, dict))


def safe_move(src: Path, dest: Path, apply: bool) -> None:
    if not src.exists():
        return
    if apply:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            stem, suf = dest.stem, dest.suffix
            dest = dest.parent / f"{stem}__{int(time.time())}{suf}"
        shutil.move(str(src), str(dest))


def safe_unlink(path: Path, apply: bool) -> None:
    if path.exists() and apply:
        path.unlink()


def safe_rmtree(path: Path, apply: bool) -> None:
    if path.exists() and apply:
        shutil.rmtree(path)


def atomic_write_json(path: Path, data: dict, apply: bool) -> None:
    if not apply:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit and clean up onm-library bloat, orphaned entries, and legacy duplicates.")
    parser.add_argument("--library-dir", type=str, default=None, help="Override LIBRARY_BASE_DIR.")
    parser.add_argument("--apply", action="store_true", help="Apply changes (default is dry-run).")
    parser.add_argument("--keep-bundles", type=int, default=5, help="Number of newest onm_context bundles to retain per tier (default: 5).")
    parser.add_argument("--session-days", type=int, default=7, help="Prune ui_sessions older than N days (default: 7).")
    parser.add_argument("--github-cache-days", type=int, default=45, help="Prune cache/github_items older than N days (default: 45).")
    parser.add_argument("--min-fireflies-chars", type=int, default=40, help="Minimum transcript text chars for verified Fireflies archive (default: 40).")
    args = parser.parse_args()

    base = resolve_library_dir(args.library_dir)
    if not base.exists():
        raise SystemExit(f"Library directory does not exist: {base}")

    cfg = load_bot_config()
    watch_repos = cfg.get("github", {}).get("watch_repos", [])
    doc_repo_tiers = {r["key"]: r.get("audience_tier", "ec") for r in watch_repos if "docs" in r.get("modes", [])}
    act_repo_tiers = {r["key"]: r.get("audience_tier", "ec") for r in watch_repos if "activity" in r.get("modes", [])}

    archive_dir = base / "archive"
    sources_dir = base / "sources"
    artifacts_dir = base / "artifacts"
    summaries_dir = artifacts_dir / "summaries"
    bundles_dir = artifacts_dir / "bundles"
    meta_dir = base / "meta"
    cache_dir = base / "cache"
    state_dir = base / "state"
    lib_path = base / "library.json"

    print(f"Library Dir: {base}")
    print(f"Mode:        {'APPLY' if args.apply else 'DRY-RUN (no files modified)'}\n")

    lib_data: dict[str, dict] = {}
    if lib_path.exists():
        lib_data = json.loads(lib_path.read_text(encoding="utf-8"))

    stats = {
        "fireflies_noise_quarantined": 0,
        "fireflies_old_blanks_archived": 0,
        "fireflies_export_archived": 0,
        "superseded_ec_archived": 0,
        "superseded_drafts_archived": 0,
        "events_temp_sets_deleted": 0,
        "events_dir_archived": 0,
        "lib_pruned_missing_path": 0,
        "lib_pruned_unconfigured_snap": 0,
        "lib_pruned_empty_discord": 0,
        "lib_pruned_noise_fireflies": 0,
        "lib_pruned_superseded": 0,
        "lib_tier_fixed": 0,
        "lib_summary_hash_backfilled": 0,
        "orphan_empty_summaries_deleted": 0,
        "orphan_summaries_archived": 0,
        "bundles_pruned": 0,
        "historical_bundles_archived": 0,
        "ui_sessions_pruned": 0,
        "github_cache_pruned": 0,
        "root_txt_archived": 0,
    }
    bytes_freed_or_archived = 0
    lib_dirty = False

    # 1. Quarantine Fireflies noise stubs (< min_fireflies_chars) out of sources/fireflies/raw
    ff_raw_dir = sources_dir / "fireflies" / "raw"
    ff_fmt_dir = sources_dir / "fireflies" / "formatted"
    ff_blanks_dir = sources_dir / "fireflies" / "blanks"
    quarantined_noise_ids: set[str] = set()

    if ff_raw_dir.exists():
        for jp in sorted(ff_raw_dir.glob("*.json")):
            try:
                data = json.loads(jp.read_text(encoding="utf-8"))
                tid = str(data.get("id") or jp.stem)
                if sentence_char_count(data) < args.min_fireflies_chars:
                    quarantined_noise_ids.add(tid)
                    print(f"  [noise fireflies] {jp.name} ({sentence_char_count(data)} chars) -> blanks/")
                    safe_move(jp, ff_blanks_dir / jp.name, args.apply)
                    if ff_fmt_dir.exists():
                        for fp in ff_fmt_dir.glob(f"*_{tid}.txt"):
                            bytes_freed_or_archived += fp.stat().st_size
                            safe_move(fp, archive_dir / "fireflies_noise_stubs" / fp.name, args.apply)
                    entry_id = f"fireflies:{tid}"
                    if entry_id in lib_data:
                        del lib_data[entry_id]
                        lib_dirty = True
                        stats["lib_pruned_noise_fireflies"] += 1
                    stats["fireflies_noise_quarantined"] += 1
            except Exception as e:
                print(f"  ⚠️ Could not inspect {jp}: {e}")

    # 2. Archive old non-pending Fireflies blanks
    pending_ids: set[str] = set()
    pending_path = state_dir / "fireflies" / "pending_transcription.json"
    if pending_path.exists():
        try:
            pending_ids = set((json.loads(pending_path.read_text(encoding="utf-8")).get("items") or {}).keys())
        except Exception:
            pending_ids = set()

    if ff_blanks_dir.exists():
        for bp in sorted(ff_blanks_dir.glob("*.json")):
            tid = bp.stem
            if tid in pending_ids or tid in quarantined_noise_ids:
                continue
            print(f"  [stale blank] {bp.name} -> archive/fireflies_blanks/")
            bytes_freed_or_archived += bp.stat().st_size
            safe_move(bp, archive_dir / "fireflies_blanks" / bp.name, args.apply)
            stats["fireflies_old_blanks_archived"] += 1

    # 3. Verify & archive legacy fireflies-export/
    legacy_ff = base / "fireflies-export"
    if legacy_ff.exists():
        raw_ids = {p.stem for p in ff_raw_dir.glob("*.json")} if ff_raw_dir.exists() else set()
        blank_ids = {p.stem for p in ff_blanks_dir.glob("*.json")} if ff_blanks_dir.exists() else set()
        archived_blank_ids = {p.stem for p in (archive_dir / "fireflies_blanks").glob("*.json")} if (archive_dir / "fireflies_blanks").exists() else set()
        known_ids = raw_ids | blank_ids | archived_blank_ids | quarantined_noise_ids

        missing_from_canonical: list[str] = []
        for jp in legacy_ff.rglob("*.json"):
            try:
                data = json.loads(jp.read_text(encoding="utf-8"))
                tid = str(data.get("id") or "")
                if tid and sentence_char_count(data) >= args.min_fireflies_chars and tid not in known_ids:
                    missing_from_canonical.append(f"{tid} ({jp.name})")
            except Exception:
                continue

        if missing_from_canonical:
            print(f"  ⚠️ NOT archiving fireflies-export/: {len(missing_from_canonical)} unmigrated ID(s): {missing_from_canonical[:5]}")
        else:
            sz = sum(p.stat().st_size for p in legacy_ff.rglob("*") if p.is_file())
            bytes_freed_or_archived += sz
            print(f"  [legacy fireflies-export] 100% parity verified ({sz / 1024:.1f} KB) -> archive/fireflies-export/")
            safe_move(legacy_ff, archive_dir / "fireflies-export", args.apply)
            stats["fireflies_export_archived"] = 1

    # 4. Move superseded ec_meetings and drafts/research/transcripts listed in meta/reconciled_transcripts.json
    reconciled_path = meta_dir / "reconciled_transcripts.json"
    if reconciled_path.exists():
        reconciled = json.loads(reconciled_path.read_text(encoding="utf-8"))
        for fname in reconciled.get("superseded_ec_meetings", []):
            src = sources_dir / "ec_meetings" / fname
            if src.exists():
                bytes_freed_or_archived += src.stat().st_size
                print(f"  [superseded ec] {fname} -> archive/superseded_ec_meetings/")
                safe_move(src, archive_dir / "superseded_ec_meetings" / fname, args.apply)
                stats["superseded_ec_archived"] += 1
            entry_id = f"ec:{Path(fname).stem}"
            if entry_id in lib_data:
                del lib_data[entry_id]
                lib_dirty = True
                stats["lib_pruned_superseded"] += 1

        for fname in reconciled.get("superseded_drafts_transcripts", []):
            src = base / "drafts" / "research" / "transcripts" / fname
            if src.exists():
                bytes_freed_or_archived += src.stat().st_size
                print(f"  [superseded draft transcript] {fname} -> archive/superseded_drafts_transcripts/")
                safe_move(src, archive_dir / "superseded_drafts_transcripts" / fname, args.apply)
                stats["superseded_drafts_archived"] += 1

    # 5. Remove rebuild_sets/remaining_sets and move sources/events -> archive/events
    events_dir = sources_dir / "events"
    if events_dir.exists():
        for sub_name in ("rebuild_sets", "remaining_sets"):
            sub_dir = events_dir / "transcripts" / sub_name
            if sub_dir.exists():
                sz = sum(p.stat().st_size for p in sub_dir.rglob("*") if p.is_file())
                bytes_freed_or_archived += sz
                print(f"  [delete temp sets] sources/events/transcripts/{sub_name}/ ({sz / 1024:.1f} KB)")
                safe_rmtree(sub_dir, args.apply)
                stats["events_temp_sets_deleted"] += 1
        print("  [move events] sources/events/ -> archive/events/")
        safe_move(events_dir, archive_dir / "events", args.apply)
        stats["events_dir_archived"] = 1

    # 6. GC library.json entries, align snapshot_doc tiers, and backfill summary_source_hash
    for eid in list(lib_data.keys()):
        entry = lib_data[eid]
        src_type = entry.get("source_type")
        src_path_str = entry.get("source_path")
        src_p = Path(src_path_str) if src_path_str else None
        cat = entry.get("category_tag")

        if src_type == "snapshot_doc" and cat not in doc_repo_tiers:
            del lib_data[eid]
            lib_dirty = True
            stats["lib_pruned_unconfigured_snap"] += 1
            continue

        if src_type == "github_activity" and cat not in act_repo_tiers:
            del lib_data[eid]
            lib_dirty = True
            stats["lib_pruned_unconfigured_snap"] += 1
            continue

        if src_p and not src_p.exists():
            del lib_data[eid]
            lib_dirty = True
            stats["lib_pruned_missing_path"] += 1
            continue

        if src_type == "discord_history":
            is_empty = entry.get("exclusion_reason") == "empty_period"
            if not is_empty and src_p and src_p.exists():
                if "*No messages found for this period.*" in src_p.read_text(encoding="utf-8", errors="ignore"):
                    is_empty = True
            if is_empty:
                del lib_data[eid]
                lib_dirty = True
                stats["lib_pruned_empty_discord"] += 1
                continue

        if src_type == "snapshot_doc" and cat in doc_repo_tiers:
            expected_tier = doc_repo_tiers[cat]
            if entry.get("audience_tier") != expected_tier:
                entry["audience_tier"] = expected_tier
                lib_dirty = True
                stats["lib_tier_fixed"] += 1
        elif src_type == "github_activity" and cat in act_repo_tiers:
            expected_tier = act_repo_tiers[cat]
            if entry.get("audience_tier") != expected_tier:
                entry["audience_tier"] = expected_tier
                lib_dirty = True
                stats["lib_tier_fixed"] += 1

        sum_p_str = entry.get("summary_path")
        if sum_p_str and src_p and src_p.exists() and not entry.get("summary_source_hash"):
            sum_p = Path(sum_p_str)
            if sum_p.exists():
                disk_hash = sha256_file(src_p)
                if entry.get("content_hash") == disk_hash and sum_p.stat().st_mtime >= src_p.stat().st_mtime:
                    entry["summary_source_hash"] = disk_hash
                    lib_dirty = True
                    stats["lib_summary_hash_backfilled"] += 1

    # 7. Prune orphaned summaries in artifacts/summaries/
    referenced_summaries = {
        Path(v["summary_path"]).resolve()
        for v in lib_data.values()
        if v.get("summary_path") and not v.get("excluded")
    }
    if summaries_dir.exists():
        for sp in sorted(summaries_dir.glob("*.md")):
            if sp.resolve() in referenced_summaries:
                continue
            bytes_freed_or_archived += sp.stat().st_size
            text = sp.read_text(encoding="utf-8", errors="ignore")
            is_empty_stub = ("No activity recorded for this period." in text) or (sp.stat().st_size < 300)
            if is_empty_stub:
                print(f"  [delete empty summary] {sp.name}")
                safe_unlink(sp, args.apply)
                stats["orphan_empty_summaries_deleted"] += 1
            else:
                print(f"  [archive orphan summary] {sp.name} -> archive/orphaned_summaries/")
                safe_move(sp, archive_dir / "orphaned_summaries" / sp.name, args.apply)
                stats["orphan_summaries_archived"] += 1

    # 8. Prune old bundles in artifacts/bundles/ & move historical_archive / root onm-library.txt
    if bundles_dir.exists():
        for hp in sorted(bundles_dir.glob("historical_archive_*.txt")):
            bytes_freed_or_archived += hp.stat().st_size
            print(f"  [archive historical bundle] {hp.name} -> archive/bundles/")
            safe_move(hp, archive_dir / "bundles" / hp.name, args.apply)
            stats["historical_bundles_archived"] += 1

        tiered: dict[str, list[Path]] = {}
        legacy_bundles: list[Path] = []
        for bp in sorted(bundles_dir.iterdir()):
            if not bp.is_file() or not bp.name.startswith("onm_context_"):
                continue
            m = re.match(r"^onm_context_(ec|onr_dev|volunteer|public)_\d{8}_\d{6}\.xml$", bp.name)
            if m:
                tiered.setdefault(m.group(1), []).append(bp)
            else:
                legacy_bundles.append(bp)

        for tier_name, files in tiered.items():
            files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            for stale in files[args.keep_bundles:]:
                bytes_freed_or_archived += stale.stat().st_size
                safe_unlink(stale, args.apply)
                stats["bundles_pruned"] += 1

        legacy_keep = 0 if "ec" in tiered else min(2, args.keep_bundles)
        legacy_bundles.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in legacy_bundles[legacy_keep:]:
            bytes_freed_or_archived += stale.stat().st_size
            safe_unlink(stale, args.apply)
            stats["bundles_pruned"] += 1

    root_dump = base / "onm-library.txt"
    if root_dump.exists():
        bytes_freed_or_archived += root_dump.stat().st_size
        print("  [archive root dump] onm-library.txt -> archive/onm-library.txt")
        safe_move(root_dump, archive_dir / "onm-library.txt", args.apply)
        stats["root_txt_archived"] = 1

    # 9. Prune expired ui_sessions and stale cache/github_items
    ui_dir = state_dir / "ui_sessions"
    if ui_dir.exists():
        cutoff = time.time() - (args.session_days * 86400)
        for sp in ui_dir.glob("*.json"):
            if sp.stat().st_mtime < cutoff:
                bytes_freed_or_archived += sp.stat().st_size
                safe_unlink(sp, args.apply)
                stats["ui_sessions_pruned"] += 1

    gh_items_dir = cache_dir / "github_items"
    if gh_items_dir.exists():
        cutoff = time.time() - (args.github_cache_days * 86400)
        for gp in gh_items_dir.glob("*.xml"):
            if gp.stat().st_mtime < cutoff:
                bytes_freed_or_archived += gp.stat().st_size
                safe_unlink(gp, args.apply)
                stats["github_cache_pruned"] += 1

    if lib_dirty:
        atomic_write_json(lib_path, lib_data, args.apply)

    print("\n=== CLEANUP SUMMARY ===")
    for k, v in stats.items():
        if v:
            print(f"  {k}: {v}")
    print(f"  remaining_library_entries: {len(lib_data)}")
    print(f"  total_reclaimed_or_archived: {bytes_freed_or_archived / (1024 * 1024):.2f} MB")
    if not args.apply:
        print("\nDRY-RUN ONLY — re-run with `--apply` to execute.")
    else:
        print("\n✅ Phase 2 library cleanup applied cleanly.")


if __name__ == "__main__":
    main()
