#!/usr/bin/env python3
import asyncio
import sys
import os
from pathlib import Path
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import config
from context_engine.library_index import ContextLibrary
from pipeline.ingest.github_repo import fetch_markdown
from pipeline.ingest.github_activity import fetch_activity
from services.cache import is_stale, hash_of


async def sync_snapshots() -> tuple[int, int, str]:
    logs = []

    def log(msg):
        print(msg)
        logs.append(msg)

    log(">>> Syncing GitHub Snapshot Documents & Activity <<<")
    lib = ContextLibrary()

    docs_repos = [r for r in config.GITHUB_REPOS if "docs" in r.modes]
    act_repos = [r for r in config.GITHUB_REPOS if "activity" in r.modes]

    updated_count = 0
    skipped_count = 0

    active_doc_ids: dict[str, set[str]] = {}
    succeeded_doc_keys: set[str] = set()
    active_act_ids: set[str] = set()
    succeeded_act_keys: set[str] = set()

    with lib.batch():
        for repo_conf in docs_repos:
            log(f"Fetching markdown for {repo_conf.owner}/{repo_conf.repo}...")
            try:
                repo_content = await fetch_markdown(repo_conf.owner, repo_conf.repo)
                repo_cache_dir = Path(config.GITHUB_DATA_DIR) / "repos" / f"{repo_conf.owner}_{repo_conf.repo}"
                seen_ids: set[str] = set()

                for rel_path, _ in repo_content.markdown_files.items():
                    entry_id = f"snapshot:{repo_conf.key}:{rel_path}"
                    seen_ids.add(entry_id)
                    source_p = repo_cache_dir / rel_path

                    existing_entry = lib.get(entry_id)
                    if existing_entry and not is_stale(existing_entry, source_p) and existing_entry.audience_tier == repo_conf.audience_tier:
                        skipped_count += 1
                        continue

                    log(f"  -> Updating snapshot: {rel_path}")
                    lib.add_or_update(
                        entry_id=entry_id,
                        title=f"{repo_conf.repo} - {rel_path}",
                        date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                        source_type="snapshot_doc",
                        category_tag=repo_conf.key,
                        source_path=str(source_p),
                        content_hash=hash_of(source_p),
                        audience_tier=repo_conf.audience_tier,
                    )
                    updated_count += 1

                active_doc_ids[repo_conf.key] = seen_ids
                succeeded_doc_keys.add(repo_conf.key)
            except Exception as e:
                log(f"❌ Error processing docs for repo {repo_conf.repo}: {e}")

        for repo_conf in act_repos:
            log(f"Fetching activity for {repo_conf.owner}/{repo_conf.repo}...")
            try:
                bundle = await fetch_activity(owner=repo_conf.owner, repo=repo_conf.repo, days_closed=14)
                entry_id = f"snapshot_activity:{repo_conf.key}"
                if bundle.formatted_markdown.strip():
                    rel_path = f"{repo_conf.repo}_activity.md"
                    repo_cache_dir = Path(config.GITHUB_DATA_DIR) / "repos" / f"{repo_conf.owner}_{repo_conf.repo}"
                    repo_cache_dir.mkdir(parents=True, exist_ok=True)
                    source_p = repo_cache_dir / rel_path

                    source_p.write_text(bundle.formatted_markdown, encoding="utf-8")
                    active_act_ids.add(entry_id)
                    succeeded_act_keys.add(repo_conf.key)

                    existing_entry = lib.get(entry_id)
                    if existing_entry and not is_stale(existing_entry, source_p) and existing_entry.audience_tier == repo_conf.audience_tier:
                        skipped_count += 1
                        continue

                    log(f"  -> Updating activity snapshot: {rel_path}")
                    lib.add_or_update(
                        entry_id=entry_id,
                        title=f"{repo_conf.repo} - Recent Activity",
                        date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                        source_type="github_activity",
                        category_tag=repo_conf.key,
                        source_path=str(source_p),
                        content_hash=hash_of(source_p),
                        audience_tier=repo_conf.audience_tier,
                    )
                    updated_count += 1
            except Exception as e:
                log(f"❌ Error processing activity for repo {repo_conf.repo}: {e}")

        configured_doc_keys = {r.key for r in docs_repos}
        configured_act_keys = {r.key for r in act_repos}
        pruned = 0

        for entry_id, entry in list(lib.entries.items()):
            if entry.source_type == "snapshot_doc":
                missing_disk = bool(entry.source_path and not Path(entry.source_path).exists())
                unconfigured = entry.category_tag not in configured_doc_keys
                removed_in_repo = (
                    entry.category_tag in succeeded_doc_keys
                    and entry_id not in active_doc_ids.get(entry.category_tag, set())
                )
                if missing_disk or unconfigured or removed_in_repo:
                    lib.delete(entry_id)
                    pruned += 1
            elif entry.source_type == "github_activity":
                missing_disk = bool(entry.source_path and not Path(entry.source_path).exists())
                unconfigured = entry.category_tag not in configured_act_keys
                if missing_disk or unconfigured:
                    lib.delete(entry_id)
                    pruned += 1

        if pruned:
            updated_count += pruned
            log(f"  🧹 Pruned {pruned} stale/unconfigured snapshot entries.")

    log(f"\n✅ Snapshot Sync Complete. Updated {updated_count} files, skipped {skipped_count} unchanged files.")
    return updated_count, skipped_count, "\n".join(logs)


def main():
    asyncio.run(sync_snapshots())


if __name__ == "__main__":
    main()
