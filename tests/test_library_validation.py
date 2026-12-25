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


def test_transcript_metadata_and_comma_separated_discord_channels(isolated_library_env):
    sum_dir = isolated_library_env / "artifacts" / "summaries"
    sum_dir.mkdir(parents=True, exist_ok=True)
    tr_sum = sum_dir / "summary_spiker.md"
    tr_sum.write_text("## Executive Snapshot\nSpiker+ FPGA collaboration call.\n", encoding="utf-8")

    ch_cur = sum_dir / "d_cur.md"
    ch_cur.write_text("Curation summary", encoding="utf-8")
    ch_tech = sum_dir / "d_tech.md"
    ch_tech.write_text("Tech contributors summary", encoding="utf-8")
    ch_other = sum_dir / "d_other.md"
    ch_other.write_text("UNRELATED_SOCIAL_CHAT", encoding="utf-8")

    lib = ContextLibrary()
    with lib.batch():
        lib.add_or_update(
            "fireflies:spiker1",
            title="Spiker+ FPGA Call",
            date="2026-12-22",
            source_type="meeting_transcript",
            category_tag="onr-meeting",
            summary_path=str(tr_sum),
            summary_prompt_version="v2",
            audience_tier="onr_dev",
        )
        lib.add_or_update("discord:hardware-software-curation:2026-12", title="Cur", date="2026-12-01", source_type="discord_history", category_tag="hardware-software-curation", summary_path=str(ch_cur), audience_tier="volunteer")
        lib.add_or_update("discord:tech-contributors:2026-12", title="Tech", date="2026-12-01", source_type="discord_history", category_tag="tech-contributors", summary_path=str(ch_tech), audience_tier="volunteer")
        lib.add_or_update("discord:social-media:2026-12", title="Soc", date="2026-12-01", source_type="discord_history", category_tag="social-media", summary_path=str(ch_other), audience_tier="volunteer")

    req = ContextBuildRequest(
        profile="compact",
        discord="hardware-software-curation,tech-contributors",
        transcripts="onr-meeting",
        github="",
        max_tier="onr_dev",
        intent="agenda",
    )
    with patch("context_engine.builder.search_issues", AsyncMock(return_value=[])):
        xml_str, _, _ = asyncio.run(build_bundle(req, "@t", lib))

    root = ET.fromstring(xml_str)
    tr = root.find(".//meeting_transcripts/transcript")
    assert tr is not None
    assert tr.attrib["title"] == "Spiker+ FPGA Call"
    assert tr.attrib["source_id"] == "fireflies:spiker1"
    assert tr.attrib["prompt_version"] == "v2"
    assert "Curation summary" in xml_str
    assert "Tech contributors summary" in xml_str
    assert "UNRELATED_SOCIAL_CHAT" not in xml_str
    assert root.find("system_directive") is not None
    assert root.find("agenda_briefing") is not None


def test_shareable_ec_bundle_and_multi_repo_sla_map(isolated_library_env, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from context_engine.builder import _build_active_governance_map, render_markdown_bundle
    from models.github import GitHubIssue, GitHubUser

    meta_dir = isolated_library_env / "meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "entity_glossary.json").write_text(json.dumps({
        "known_non_persons": ["ONM Bot"],
        "alice-chair": {
            "canonical_name": "Alice Chair",
            "email": "alice.private@example.com",
            "notes": "CANDID_INTERNAL_NOTE",
            "role": "Governance Chair",
        },
    }), encoding="utf-8")
    d_dir = isolated_library_env / "sources" / "discord" / "leadership"
    d_dir.mkdir(parents=True, exist_ok=True)
    d_log = d_dir / "2026-12.txt"
    d_log.write_text("Ping alice.private@example.com for details.", encoding="utf-8")

    lib = ContextLibrary()
    lib.add_or_update(
        "discord:leadership:2026-12",
        title="Leadership",
        date="2026-12-01",
        source_type="discord_history",
        category_tag="leadership",
        source_path=str(d_log),
        audience_tier="ec",
    )

    req = ContextBuildRequest(profile="full", discord="all", transcripts="all", github="", max_tier="ec", shareable=True, intent="agenda")
    with patch("context_engine.builder.search_issues", AsyncMock(return_value=[])):
        xml_str, _, _ = asyncio.run(build_bundle(req, "@t", lib))

    assert "alice.private@example.com" not in xml_str
    assert "CANDID_INTERNAL_NOTE" not in xml_str
    assert "Alice Chair" in xml_str

    md_str = render_markdown_bundle(xml_str)
    assert "# ONM Context Bundle" in md_str
    assert "## System Directive & Starter Prompts" in md_str
    assert "alice.private@example.com" not in md_str
    assert "CANDID_INTERNAL_NOTE" not in md_str

    monkeypatch.setattr(config, "GITHUB_REPOS", [
        config.GitHubRepoSource(key="comms", owner="open-neuromorphic", repo="communications", modes=("activity",), audience_tier="public"),
        config.GitHubRepoSource(key="site", owner="open-neuromorphic", repo="open-neuromorphic.github.io", modes=("activity",), audience_tier="public"),
    ])
    now = datetime.now(timezone.utc)
    fake_items = {
        "repo:open-neuromorphic/communications is:open": [
            GitHubIssue(number=172, title="72h policy", state="open", html_url="https://example.com/172", user=GitHubUser(login="neural-loop"), created_at=(now - timedelta(days=4)).isoformat()),
        ],
        "repo:open-neuromorphic/open-neuromorphic.github.io is:open": [
            GitHubIssue(number=537, title="HW entry", state="open", html_url="https://example.com/537", user=GitHubUser(login="neural-loop"), created_at=(now - timedelta(days=10)).isoformat(), pull_request={"url": "https://example.com/pr/537"}),
        ],
    }

    async def fake_search(q):
        return fake_items.get(q, [])

    with patch("context_engine.builder.search_issues", side_effect=fake_search):
        gov_xml = asyncio.run(_build_active_governance_map("public"))

    assert 'repo="communications"' in gov_xml
    assert 'sla_status="overdue_72h"' in gov_xml
    assert 'repo="open-neuromorphic.github.io"' in gov_xml
    assert 'sla_status="overdue_7d"' in gov_xml


def test_build_library_bundle_presets_and_receipt(isolated_library_env):
    from ops.build_library_bundle import build_preset_bundle

    meta_dir = isolated_library_env / "meta"
    sum_dir = isolated_library_env / "artifacts" / "summaries"
    meta_dir.mkdir(parents=True, exist_ok=True)
    sum_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "entity_glossary.json").write_text(json.dumps({
        "known_non_persons": ["ONM Bot"],
        "alice-chair": {"canonical_name": "Alice Chair", "email": "alice@secret.test", "notes": "INTERNAL_ONLY"},
    }), encoding="utf-8")

    cur_s = sum_dir / "cur.md"
    cur_s.write_text("Curation discussion summary.", encoding="utf-8")
    ec_s = sum_dir / "ec.md"
    ec_s.write_text("EC secret summary.", encoding="utf-8")
    uncat_s = sum_dir / "uncat.md"
    uncat_s.write_text("Uncategorized call.", encoding="utf-8")

    lib = ContextLibrary()
    with lib.batch():
        lib.add_or_update("discord:hardware-software-curation:2026-12", title="Cur", date="2026-12-20", source_type="discord_history", category_tag="hardware-software-curation", summary_path=str(cur_s), audience_tier="volunteer")
        lib.add_or_update("ec:2026-12-20", title="Secret EC Meeting", date="2026-12-20", source_type="ec_transcript", category_tag="ec-meeting", summary_path=str(ec_s), audience_tier="ec")
        lib.add_or_update("fireflies:u1", title="Uncat Call", date="2026-12-20", source_type="meeting_transcript", category_tag="uncategorized", summary_path=str(uncat_s), audience_tier="ec")

    out_vol = isolated_library_env / "vol_curation.md"
    receipt_vol = asyncio.run(build_preset_bundle(preset_name="volunteer:curation", out_path=str(out_vol), lib=lib))
    assert receipt_vol["ok"] is True
    assert receipt_vol["private_email_leaks"] == 0
    assert receipt_vol["internal_notes_stripped"] is True
    assert receipt_vol["excluded_higher_tier_count"] == 2
    vol_text = out_vol.read_text(encoding="utf-8")
    assert "Curation discussion summary." in vol_text
    assert "Secret EC Meeting" not in vol_text
    assert "alice@secret.test" not in vol_text

    out_ag = isolated_library_env / "lead_agenda.md"
    receipt_ag = asyncio.run(build_preset_bundle(preset_name="leadership:agenda", out_path=str(out_ag), lib=lib))
    assert receipt_ag["ok"] is True
    assert receipt_ag["shareable"] is True
    assert receipt_ag["private_email_leaks"] == 0
    assert receipt_ag["internal_notes_stripped"] is True
    assert "Secret EC Meeting" in out_ag.read_text(encoding="utf-8")
    assert "INTERNAL_ONLY" not in out_ag.read_text(encoding="utf-8")


def test_iso_date_normalization_and_strict_validation(isolated_library_env):
    from models.library import LibraryEntry, normalize_iso_date

    assert normalize_iso_date("2026-11.14") == "2026-11-14"
    assert normalize_iso_date("2026/05/03") == "2026-05-03"
    assert normalize_iso_date("2026-12-01T10:00:00Z") == "2026-12-01"
    assert normalize_iso_date("2026-07") == "2026-07-01"
    with pytest.raises(ValueError):
        normalize_iso_date("2026-13-45")

    entry = LibraryEntry(id="ec:1", title="T", date="2026-11.14", source_type="ec_transcript", category_tag="ec-meeting", audience_tier="core_leadership")
    assert entry.date == "2026-11-14"
    assert entry.audience_tier == "ec"

    sum_dir = isolated_library_env / "artifacts" / "summaries"
    meta_dir = isolated_library_env / "meta"
    sum_dir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)
    bad_sum = sum_dir / "summary_bad_date.md"
    bad_sum.write_text("---\nsource_id: ec:bad\nsource_date: 2026-11.14\naudience_tier: ec\n---\n\n" + ("Valid prose " * 15), encoding="utf-8")
    (isolated_library_env / "library.json").write_text(json.dumps({
        "ec:bad": {
            "id": "ec:bad",
            "title": "Bad Date",
            "date": "2026-11.14",
            "source_type": "ec_transcript",
            "category_tag": "ec-meeting",
            "summary_path": str(bad_sum),
            "audience_tier": "ec",
        }
    }), encoding="utf-8")

    rep = validate_library(isolated_library_env, test_bundles=False)
    assert rep["ok"] is False
    assert any("non-ISO dates" in e for e in rep["errors"])
    assert any("non-ISO source_date" in e for e in rep["errors"])


def test_core_leadership_alias_layer_and_fireflies_rules(isolated_library_env, monkeypatch):
    from models.fireflies import FirefliesOverride
    from ops.build_library_bundle import build_preset_bundle
    from pipeline.ingest.fireflies import classify_fireflies_meeting
    from utils.checks import _has_permission

    req = ContextBuildRequest(profile="compact", max_tier="core_leadership")
    assert req.max_tier == "ec"

    ov = FirefliesOverride(audience_tier="core_leadership")
    assert ov.audience_tier == "ec"

    role = MagicMock()
    role.id = 424242
    member = MagicMock()
    member.guild_permissions.administrator = False
    member.roles = [role]
    monkeypatch.setattr(config, "OPERATION_ROLES", {"ec_admin": [424242], "core_leadership": [424242]})
    assert _has_permission(member, "core_leadership") is True
    assert _has_permission(member, "ec_admin") is True

    monkeypatch.setattr(config, "FIREFLIES_CLASSIFICATION_RULES", [
        {"pattern": r"(?i)\b(core\s*leadership|ec\s*meeting|executive\s*committee)\b|^ec$", "source_type": "ec_transcript", "category_tag": "ec-meeting", "audience_tier": "ec"},
        {"pattern": r"(?i)(onr\s*weekly|\bspiker\b|polito|politecnico|exploring\s+fpga\s+collaboration)", "source_type": "meeting_transcript", "category_tag": "onr-meeting", "audience_tier": "onr_dev"},
    ])
    st, cat, tier, _ = classify_fireflies_meeting("ONM Core Leadership Meeting")
    assert (st, cat, tier) == ("ec_transcript", "ec-meeting", "ec")
    st2, cat2, tier2, _ = classify_fireflies_meeting("Spiker+ and Open Neuromorphic: exploring FPGA collaboration")
    assert (st2, cat2, tier2) == ("meeting_transcript", "onr-meeting", "onr_dev")

    meta_dir = isolated_library_env / "meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "entity_glossary.json").write_text('{"known_non_persons": []}', encoding="utf-8")
    out = isolated_library_env / "clt_agenda.md"
    receipt = asyncio.run(build_preset_bundle(preset_name="core-leadership:agenda", out_path=str(out), lib=ContextLibrary()))
    assert receipt["ok"] is True
    assert receipt["preset"] == "core-leadership:agenda"
    assert receipt["shareable"] is True
