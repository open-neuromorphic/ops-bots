#!/usr/bin/env python3
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import config
from context_engine.library_index import ContextLibrary
from ops.sync_sources import sync_all_sources
from pipeline.ingest.fireflies import (
    fetch_quota,
    list_prune_candidates,
    prune_recordings,
    sync_fireflies,
)
from services.http import close_session


async def _run(args) -> None:
    try:
        lib = ContextLibrary()

        if args.status:
            quota = await fetch_quota()
            print(f"Fireflies Quota: {quota.minutes_consumed:.1f} / {config.FIREFLIES_QUOTA_MINUTES} min ({quota.num_transcripts} transcripts)")
            return

        if not args.prune:
            res = await sync_fireflies()
            sync_all_sources()
            q = res.quota
            print("\n=== FIREFLIES SYNC SUMMARY ===")
            if q:
                pct = (q.minutes_consumed / max(1, config.FIREFLIES_QUOTA_MINUTES)) * 100
                print(f"Quota:           {q.minutes_consumed:.1f} / {config.FIREFLIES_QUOTA_MINUTES} min ({pct:.0f}%)")
                if q.minutes_consumed >= config.FIREFLIES_ALERT_MINUTES:
                    print("⚠️  WARNING: Quota above alert threshold! Run with --prune to free space safely.")
            print(f"Remote total:    {res.total_remote}")
            print(f"Already stored:  {res.already_verified}")
            print(f"Newly archived:  {res.newly_archived}")
            print(f"Rescued pending: {res.rescued_from_pending}")
            print(f"Pending (empty): {len(res.pending_untranscribed)}")
            for p in res.pending_untranscribed:
                print(f"  - [{p.date}] {p.title} ({p.recording_id}) status={p.summary_status} url={p.transcript_url}")
            for err in res.errors:
                print(f"  ❌ {err}")
            return

        candidates = await list_prune_candidates(lib=lib, before_date=args.before, limit=args.limit)
        if not candidates:
            print("No verified & indexed Fireflies recordings eligible to prune.")
            return

        total_min = sum(c.duration_minutes for c in candidates)
        print(f"\n=== PRUNE CANDIDATES ({len(candidates)} verified recordings, ~{total_min:.1f} min) ===")
        for c in candidates:
            print(f"  - {c.date} | {c.duration_minutes:5.1f}m | [{c.audience_tier}] {c.title} ({c.recording_id})")

        if not args.execute:
            print("\nDRY RUN — nothing was deleted. Re-run with --prune --execute to delete from Fireflies.")
            return

        confirm = input(f"\nType DELETE to remove {len(candidates)} verified recordings from Fireflies: ").strip()
        if confirm != "DELETE":
            print("Aborted.")
            return

        prune_res = await prune_recordings([c.recording_id for c in candidates], lib=lib)
        print(f"\nDeleted: {len(prune_res.deleted_ids)} (~{prune_res.freed_minutes:.1f} min freed)")
        for s in prune_res.skipped:
            print(f"  Skipped: {s}")
        for f in prune_res.failed:
            print(f"  Failed:  {f}")
    finally:
        await close_session()


def main():
    parser = argparse.ArgumentParser(description="Sync Fireflies transcripts into onm-library and safely prune verified archives.")
    parser.add_argument("--status", action="store_true", help="Only print current Fireflies quota.")
    parser.add_argument("--prune", action="store_true", help="List/prune verified transcripts from Fireflies.")
    parser.add_argument("--limit", type=int, default=5, help="Max oldest verified recordings to prune (default: 5).")
    parser.add_argument("--before", type=str, default=None, help="Only prune meetings strictly before YYYY-MM-DD.")
    parser.add_argument("--execute", action="store_true", help="Actually execute deletions (default is dry-run).")
    args = parser.parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
