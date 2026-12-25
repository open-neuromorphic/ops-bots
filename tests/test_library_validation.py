import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import xml.etree.ElementTree as ET
import pytest

import config
from context_engine.builder import build_bundle
from context_engine.library_index import ContextLibrary
from models.requests import ContextBuildRequest
from ops.validate_library import validate_library
from pipeline.summarize.guide import build_guide_context, is_guide_stale, validate_guide_content


@pytest.fixture()
def isolated_library_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCES_DIR", str(tmp_path / "sources"))
    monkeypatch.setattr(config, "EC_MEETINGS_DIR", str(tmp_path / "sources" / "ec_meetings"))
    monkeypatch.setattr(config, "FIREFLIES_FMT_DIR", str(tmp_path / "sources" / "fireflies" / "formatted"))
    monkeypatch.setattr(config, "DISCORD_LOGS_DIR", str(tmp_path / "sources" / "discord"))
    monkeypatch.setattr(config, "ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(config, "SUMMARIES_DIR", str(tmp_path / "artifacts" / "summaries"))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))

    ContextLibrary._instance = None
    yield tmp_path
    ContextLibrary._instance = None


def test_guide_validator_rejects_llm_leakage_and_preserves_existing_file(isolated_library_env):
    ok, _ = validate_guide_content("wait - no! remember: Do not include any extra text outside of the JSON string!")
    assert ok is False

    ok_json, _ = validate_guide_content('{"guide_context": "leaked raw json"}')
    assert ok_json is False

    ok_good, _ = validate_guide_content("# ONM Operational Guide\n- Core Leadership Team active.")
    assert ok_good is True

    meta_dir = isolated_library_env / "meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    guide_p = meta_dir / "guide_context.md"
    guide_p.write_text("# Valid Existing Guide\n- Keep me safe.\n", encoding="utf-8")

    lib = ContextLibrary()
    bad_resp = MagicMock(content="wait - no! remember: Do not include any extra text outside of the JSON string!")
    with patch("pipeline.summarize.guide.route_with_retry", AsyncMock(return_value=bad_resp)):
        with pytest.raises(ValueError, match="GuideResponse"):
            asyncio.run(build_guide_context(lib))

    # Existing valid guide must remain untouched after rejected LLM output
    assert "Keep me safe." in guide_p.read_text(encoding="utf-8")

    # Corrupted guide on disk must register as stale
    guide_p.write_text("wait - no! remember: Do not include any extra text outside of the JSON string!", encoding="utf-8")
    assert is_guide_stale(lib) is True


def test_bundle_tier_isolation_strips_private_emails_and_injects_ec_ledgers(isolated_library_env):
    meta_dir = isolated_library_env / "meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "entity_glossary.json").write_text(json.dumps({
        "known_non_persons": ["ONM Bot"],
        "alice-chair": {
            "canonical_name": "Alice Chair",
            "website_slug": "alice-chair",
            "email": "alice.private@example.com",
            "discord_id": "123456789012345678",
            "notes": "SECRET_EC_NOTE",
            "fathom_names": ["Alice Private"],
            "role": "Governance Chair",
        },
    }), encoding="utf-8")
    (meta_dir / "threads_ledger.json").write_text(json.dumps({
        "fiscal-sponsorship": {
            "title": "Fiscal Sponsorship",
            "status": "active",
            "summary": "CONFIDENTIAL_FISCAL_PLAN",
            "history": [],
        }
    }), encoding="utf-8")
    (meta_dir / "gdrive_index.json").write_text(json.dumps({
        "indexed_at": "2026-12-21T00:00:00Z",
        "account": "open.neuromorphic@gmail.com",
        "root_item_count": 2,
        "key_assets": {"members_sheet": "sheet_id_123"},
        "root_items": [{"name": "huge_list_omitted"}],
    }), encoding="utf-8")
    (meta_dir / "cross_plane_state.json").write_text(json.dumps({
        "schema_version": 2,
        "generated_at": "2026-12-25T00:00:00Z",
    }), encoding="utf-8")
    (meta_dir / "partner_pipeline.json").write_text(json.dumps({
        "partners": [{"slug": "lab-a", "organization": "Lab A"}]
    }), encoding="utf-8")

    lib = ContextLibrary()
    with patch("context_engine.builder.search_issues", AsyncMock(return_value=[])):
        pub_xml, _, _ = asyncio.run(build_bundle(ContextBuildRequest(profile="compact", max_tier="public", github=""), "@t", lib))
        onr_xml, _, _ = asyncio.run(build_bundle(ContextBuildRequest(profile="compact", max_tier="onr_dev", github=""), "@t", lib))
        ec_xml, _, _ = asyncio.run(build_bundle(ContextBuildRequest(profile="compact", max_tier="ec", github=""), "@t", lib))

    # All bundles must be well-formed XML
    for xml_text in (pub_xml, onr_xml, ec_xml):
        ET.fromstring(xml_text)

    # Non-EC tiers must never leak private emails, Discord IDs, notes, threads_ledger, or gdrive_index
    for non_ec in (pub_xml, onr_xml):
        assert "alice.private@example.com" not in non_ec
        assert "123456789012345678" not in non_ec
        assert "SECRET_EC_NOTE" not in non_ec
        assert "CONFIDENTIAL_FISCAL_PLAN" not in non_ec
        assert "<threads_ledger>" not in non_ec
        assert "<gdrive_index>" not in non_ec
        assert "Alice Chair" in non_ec

    # EC tier must include threads_ledger and compact gdrive_index (without huge root_items)
    assert "<threads_ledger>" in ec_xml and "CONFIDENTIAL_FISCAL_PLAN" in ec_xml
    assert "<gdrive_index>" in ec_xml and "sheet_id_123" in ec_xml
    assert "huge_list_omitted" not in ec_xml


def test_library_index_auto_populates_token_count_and_validator_passes(isolated_library_env):
    meta_dir = isolated_library_env / "meta"
    sum_dir = isolated_library_env / "artifacts" / "summaries"
    src_dir = isolated_library_env / "sources" / "ec_meetings"
    meta_dir.mkdir(parents=True, exist_ok=True)
    sum_dir.mkdir(parents=True, exist_ok=True)
    src_dir.mkdir(parents=True, exist_ok=True)

    src_p = src_dir / "2026-12-01.txt"
    src_p.write_text("Word " * 400, encoding="utf-8")
    sum_p = sum_dir / "summary_ec_2026-12-01.md"
    sum_p.write_text(
        "---\nsource_id: ec:2026-12-01\nsource_date: 2026-12-01\naudience_tier: ec\nprompt_version: v2\n---\n\n"
        "## Executive Snapshot\nThe Core Leadership Team reviewed open infrastructure goals and ratified the validation plan for all ops bots.\n",
        encoding="utf-8",
    )

    (meta_dir / "entity_glossary.json").write_text(json.dumps({
        "known_non_persons": ["ONM Bot"],
        "alice-chair": {"canonical_name": "Alice Chair", "email": "alice@private.test"},
    }), encoding="utf-8")
    (meta_dir / "threads_ledger.json").write_text(json.dumps({
        "governance-charter": {"title": "Governance Charter", "status": "active", "history": []}
    }), encoding="utf-8")
    (meta_dir / "guide_context.md").write_text("# Operational Guide\n- Active leadership summary.\n", encoding="utf-8")
    (meta_dir / "cross_plane_state.json").write_text(json.dumps({
        "schema_version": 2,
        "generated_at": "2026-12-25T00:00:00Z",
    }), encoding="utf-8")
    (meta_dir / "partner_pipeline.json").write_text(json.dumps({"partners": []}), encoding="utf-8")
    (meta_dir / "gdrive_index.json").write_text(json.dumps({"key_assets": {}}), encoding="utf-8")

    lib = ContextLibrary()
    lib.add_or_update(
        "ec:2026-12-01",
        title="Core Leadership Meeting",
        date="2026-12-01",
        source_type="ec_transcript",
        category_tag="ec-meeting",
        source_path=str(src_p),
        summary_path=str(sum_p),
        summary_prompt_version="v2",
        audience_tier="ec",
    )
    assert lib.get("ec:2026-12-01").token_count == 500

    report = validate_library(isolated_library_env, test_bundles=True)
    assert report["ok"] is True, report["errors"]
    assert report["library"]["token_count_populated"] == 1
    assert report["bundles"]["public"]["well_formed_xml"] is True
    assert report["bundles"]["public"]["private_email_leaks"] == 0
    assert "threads_ledger" in report["bundles"]["ec"]["sections"]

    # Corrupting guide_context.md must fail validation
    (meta_dir / "guide_context.md").write_text("wait - no! remember: Do not include any extra text outside of the JSON string!", encoding="utf-8")
    bad_report = validate_library(isolated_library_env, test_bundles=False)
    assert bad_report["ok"] is False
    assert any("guide_context.md" in e for e in bad_report["errors"])


def test_non_ec_bundles_redact_personal_emails_from_discord_logs(isolated_library_env):
    from context_engine.formatter import scan_and_redact

    raw = "Reach me at member.private@example.com or contact@open-neuromorphic.org."
    redacted, count = scan_and_redact(raw, redact_emails=True)
    assert count == 1
    assert "member.private@example.com" not in redacted
    assert "[REDACTED EMAIL]" in redacted
    assert "contact@open-neuromorphic.org" in redacted
