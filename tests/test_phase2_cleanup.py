import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

import config
from context_engine.builder import _prune_old_bundles
from context_engine.library_index import ContextLibrary
from ops.sync_snapshot_docs import sync_snapshots
from ops.sync_sources import sync_all_sources
from pipeline.ingest.github_activity import ActivityBundle
from pipeline.ingest.github_repo import RepoContent


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCES_DIR", str(tmp_path / "sources"))
    monkeypatch.setattr(config, "EC_MEETINGS_DIR", str(tmp_path / "sources" / "ec_meetings"))
    monkeypatch.setattr(config, "FATHOM_RAW_DIR", str(tmp_path / "sources" / "fathom" / "raw"))
    monkeypatch.setattr(config, "FATHOM_FMT_DIR", str(tmp_path / "sources" / "fathom" / "formatted"))
    monkeypatch.setattr(config, "FIREFLIES_DIR", str(tmp_path / "sources" / "fireflies"))
    monkeypatch.setattr(config, "FIREFLIES_RAW_DIR", str(tmp_path / "sources" / "fireflies" / "raw"))
    monkeypatch.setattr(config, "FIREFLIES_FMT_DIR", str(tmp_path / "sources" / "fireflies" / "formatted"))
    monkeypatch.setattr(config, "FIREFLIES_BLANKS_DIR", str(tmp_path / "sources" / "fireflies" / "blanks"))
    monkeypatch.setattr(config, "ONR_TRANSCRIPTS_DIR", str(tmp_path / "sources" / "onr_transcripts"))
    monkeypatch.setattr(config, "DRAFTS_RESEARCH_TRANSCRIPTS_DIR", str(tmp_path / "drafts" / "research" / "transcripts"))
    monkeypatch.setattr(config, "DISCORD_LOGS_DIR", str(tmp_path / "sources" / "discord"))
    monkeypatch.setattr(config, "GITHUB_DATA_DIR", str(tmp_path / "sources" / "github"))
    monkeypatch.setattr(config, "ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(config, "SUMMARIES_DIR", str(tmp_path / "artifacts" / "summaries"))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))

    ContextLibrary._instance = None
    yield tmp_path
    ContextLibrary._instance = None


def test_sync_snapshots_prunes_stale_entries_and_sets_repo_tier(isolated_env, monkeypatch):
    monkeypatch.setattr(config, "GITHUB_REPOS", [
        config.GitHubRepoSource(key="comms", owner="open-neuromorphic", repo="communications", modes=("docs", "activity"), audience_tier="public"),
        config.GitHubRepoSource(key="website", owner="open-neuromorphic", repo="open-neuromorphic.github.io", modes=("activity",), audience_tier="public"),
    ])

    comms_dir = Path(config.GITHUB_DATA_DIR) / "repos" / "open-neuromorphic_communications"
    comms_dir.mkdir(parents=True, exist_ok=True)
    (comms_dir / "README.md").write_text("# Comms", encoding="utf-8")

    lib = ContextLibrary()
    with lib.batch():
        lib.add_or_update("snapshot:website:content/old.md", title="Old", date="2026-07-01", source_type="snapshot_doc", category_tag="website", source_path="/tmp/missing.md", audience_tier="ec")
        lib.add_or_update("snapshot:comms:deleted.md", title="Deleted", date="2026-07-01", source_type="snapshot_doc", category_tag="comms", source_path=str(comms_dir / "deleted.md"), audience_tier="ec")

    with patch("ops.sync_snapshot_docs.fetch_markdown", AsyncMock(return_value=RepoContent(owner="open-neuromorphic", repo="communications", markdown_files={"README.md": "# Comms"}))), \
         patch("ops.sync_snapshot_docs.fetch_activity", AsyncMock(return_value=ActivityBundle(owner="open-neuromorphic", repo="comms", formatted_markdown="- #1", xml_content="<a />"))):
        asyncio.run(sync_snapshots())

    lib = ContextLibrary()
    assert lib.get("snapshot:website:content/old.md") is None
    assert lib.get("snapshot:comms:deleted.md") is None
    readme_entry = lib.get("snapshot:comms:README.md")
    assert readme_entry is not None
    assert readme_entry.audience_tier == "public"
    assert lib.get("snapshot_activity:comms").audience_tier == "public"


def test_sync_sources_prunes_missing_files_and_orphan_empty_summaries(isolated_env):
    disc_dir = Path(config.DISCORD_LOGS_DIR) / "event-coordination"
    sums_dir = Path(config.SUMMARIES_DIR)
    disc_dir.mkdir(parents=True, exist_ok=True)
    sums_dir.mkdir(parents=True, exist_ok=True)

    empty_log = disc_dir / "2026-07.txt"
    empty_log.write_text("*No messages found for this period.*", encoding="utf-8")
    orphan_sum = sums_dir / "summary_discord_event-coordination_2026-07.md"
    orphan_sum.write_text("No activity recorded.", encoding="utf-8")

    lib = ContextLibrary()
    with lib.batch():
        lib.add_or_update("discord:event-coordination:2026-07", title="Events", date="2026-07-01", source_type="discord_history", category_tag="event-coordination", source_path=str(empty_log), summary_path=str(orphan_sum))
        lib.add_or_update("ec:2026-01-01", title="Gone", date="2026-01-01", source_type="ec_transcript", category_tag="ec-meeting", source_path=str(isolated_env / "sources" / "ec_meetings" / "2026-01-01.txt"))

    sync_all_sources()
    lib = ContextLibrary()
    assert lib.get("discord:event-coordination:2026-07") is None
    assert lib.get("ec:2026-01-01") is None
    assert not orphan_sum.exists()


def test_prune_old_bundles_keeps_newest_n(tmp_path):
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    created = []
    for i in range(8):
        p = bundles / f"onm_context_ec_2026120{i}_000000.xml"
        p.write_text(f"bundle {i}", encoding="utf-8")
        os.utime(p, (1000 + i * 10, 1000 + i * 10))
        created.append(p)

    removed = _prune_old_bundles(bundles, "ec", keep=5)
    assert removed == 3
    remaining = sorted(p.name for p in bundles.glob("*.xml"))
    assert remaining == [p.name for p in created[-5:]]


def test_cleanup_library_script_dry_run_and_apply(tmp_path):
    base = tmp_path / "onm-library"
    (base / "sources" / "fireflies" / "raw").mkdir(parents=True)
    (base / "sources" / "fireflies" / "formatted").mkdir(parents=True)
    (base / "sources" / "fireflies" / "blanks").mkdir(parents=True)
    (base / "sources" / "ec_meetings").mkdir(parents=True)
    (base / "sources" / "events" / "transcripts" / "rebuild_sets").mkdir(parents=True)
    (base / "sources" / "events" / "transcripts" / "abc").mkdir(parents=True)
    (base / "sources" / "discord" / "leadership").mkdir(parents=True)
    (base / "fireflies-export" / "known-good-verified").mkdir(parents=True)
    (base / "artifacts" / "summaries").mkdir(parents=True)
    (base / "artifacts" / "bundles").mkdir(parents=True)
    (base / "meta").mkdir(parents=True)
    (base / "state" / "ui_sessions").mkdir(parents=True)
    (base / "state" / "fireflies").mkdir(parents=True)
    (base / "cache" / "github_items").mkdir(parents=True)

    # Real vs noise Fireflies
    (base / "sources" / "fireflies" / "raw" / "ff_good.json").write_text(
        json.dumps({"id": "ff_good", "sentences": [{"text": "This is a real recorded meeting with enough words to pass."}]}),
        encoding="utf-8",
    )
    (base / "sources" / "fireflies" / "raw" / "ff_noise.json").write_text(
        json.dumps({"id": "ff_noise", "sentences": [{"text": "Hello?"}]}),
        encoding="utf-8",
    )
    (base / "sources" / "fireflies" / "formatted" / "2026-12-02_Noise_ff_noise.txt").write_text("Noise", encoding="utf-8")
    (base / "artifacts" / "summaries" / "summary_fireflies_ff_noise.md").write_text("Noise summary", encoding="utf-8")

    # Legacy fireflies-export matching canonical
    (base / "fireflies-export" / "known-good-verified" / "2026-12-01_Good_ff_good.json").write_text(
        json.dumps({"id": "ff_good", "sentences": [{"text": "This is a real recorded meeting with enough words to pass."}]}),
        encoding="utf-8",
    )

    # Superseded EC + YouTube events + temp sets
    (base / "sources" / "ec_meetings" / "2026-07-18.txt").write_text("old ec", encoding="utf-8")
    (base / "meta" / "reconciled_transcripts.json").write_text(json.dumps({"superseded_ec_meetings": ["2026-07-18.txt"]}), encoding="utf-8")
    (base / "sources" / "events" / "transcripts" / "abc" / "transcript.txt").write_text("youtube talk", encoding="utf-8")
    (base / "sources" / "events" / "transcripts" / "rebuild_sets" / "set_1.txt").write_text("temp set", encoding="utf-8")

    # Old UI session
    old_sess = base / "state" / "ui_sessions" / "old.json"
    old_sess.write_text("{}", encoding="utf-8")
    old_ts = time.time() - (20 * 86400)
    os.utime(old_sess, (old_ts, old_ts))

    # Library with missing snapshot + noise fireflies
    lib_json = {
        "snapshot:website:dead.md": {
            "id": "snapshot:website:dead.md",
            "title": "Dead",
            "date": "2026-07-01",
            "source_type": "snapshot_doc",
            "category_tag": "website",
            "source_path": "/nonexistent/dead.md",
        },
        "fireflies:ff_noise": {
            "id": "fireflies:ff_noise",
            "title": "Noise",
            "date": "2026-12-02",
            "source_type": "meeting_transcript",
            "category_tag": "onr-meeting",
            "source_path": str(base / "sources" / "fireflies" / "formatted" / "2026-12-02_Noise_ff_noise.txt"),
            "summary_path": str(base / "artifacts" / "summaries" / "summary_fireflies_ff_noise.md"),
        },
    }
    (base / "library.json").write_text(json.dumps(lib_json), encoding="utf-8")

    script = Path("ops/cleanup_library.py")

    # Dry-run mutates nothing
    dry = subprocess.run([sys.executable, str(script), "--library-dir", str(base)], capture_output=True, text=True, check=True)
    assert "DRY-RUN ONLY" in dry.stdout
    assert (base / "fireflies-export").exists()
    assert (base / "sources" / "events").exists()
    assert old_sess.exists()

    # Apply mutates deterministically
    app = subprocess.run([sys.executable, str(script), "--library-dir", str(base), "--apply"], capture_output=True, text=True, check=True)
    assert "cleanup applied cleanly" in app.stdout
    assert not (base / "fireflies-export").exists()
    assert (base / "archive" / "fireflies-export").exists()
    assert not (base / "sources" / "events").exists()
    assert (base / "archive" / "events" / "transcripts" / "abc" / "transcript.txt").exists()
    assert not (base / "archive" / "events" / "transcripts" / "rebuild_sets").exists()
    assert (base / "sources" / "fireflies" / "blanks" / "ff_noise.json").exists()
    assert not (base / "sources" / "fireflies" / "raw" / "ff_noise.json").exists()
    assert not (base / "artifacts" / "summaries" / "summary_fireflies_ff_noise.md").exists()
    assert not old_sess.exists()
    assert json.loads((base / "library.json").read_text(encoding="utf-8")) == {}
