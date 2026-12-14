import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import pytest

import config
from context_engine.builder import build_bundle
from context_engine.library_index import ContextLibrary
from models.fireflies import FirefliesOverride
from models.requests import ContextBuildRequest
from ops.sync_sources import sync_all_sources
from pipeline.ingest.fireflies import (
    classify_fireflies_meeting,
    has_verified_sentences,
    is_verified_archived,
    list_prune_candidates,
    prune_recordings,
)
from pipeline.summarize.transcript import summarize_stale_transcripts
from services.cache import hash_of
from utils.checks import get_user_max_tier


@pytest.fixture()
def isolated_library(tmp_path, monkeypatch):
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
    monkeypatch.setattr(config, "ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(config, "SUMMARIES_DIR", str(tmp_path / "artifacts" / "summaries"))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))

    ContextLibrary._instance = None
    yield tmp_path
    ContextLibrary._instance = None


def test_is_verified_archived_rejects_empty_and_noise_stubs(isolated_library):
    raw_dir = Path(config.FIREFLIES_RAW_DIR)
    fmt_dir = Path(config.FIREFLIES_FMT_DIR)
    raw_dir.mkdir(parents=True, exist_ok=True)
    fmt_dir.mkdir(parents=True, exist_ok=True)

    stub_id = "01KY877SKZV4B2JPVC4YYDTA14"
    raw_p = raw_dir / f"{stub_id}.json"
    fmt_p = fmt_dir / f"2026-07-25_ONM EC Meeting_{stub_id}.txt"
    raw_p.write_text(json.dumps({"id": stub_id, "title": "ONM EC Meeting", "sentences": []}), encoding="utf-8")
    fmt_p.write_text("## Transcript\n", encoding="utf-8")

    assert has_verified_sentences({"sentences": []}) is False
    assert has_verified_sentences({"sentences": [{"text": "Okay."}, {"text": "Bye."}]}) is False
    assert is_verified_archived(raw_p, fmt_p, stub_id) is False

    raw_p.write_text(
        json.dumps({
            "id": stub_id,
            "title": "ONM EC Meeting",
            "sentences": [{"speaker_name": "A", "text": "Hello everyone, let us begin reviewing the agenda items."}],
        }),
        encoding="utf-8",
    )
    assert is_verified_archived(raw_p, fmt_p, stub_id) is True


def test_classify_fireflies_meeting_rules_and_fail_closed():
    onr_titles = [
        "ONM Research Infrastructure w/Chris Marcum",
        "Open Neurmorphic Research Collaboration / NSSP Lab",
        "OpenNeuromorphic - NeuroSYNC",
        "Open Neuromorphic Research - Research Program Collab",
        "Open Science Research Infrastructure Discussion",
        "Discussion Regarding RANC and Potential Collaboration with Open-Neuromorphic",
        "ModNEF and Open Neuromorphic: exploring FPGA collaboration",
        "ONR Weekly Discussion",
        "CList & PaP Process Brainstorm",
    ]
    for title in onr_titles:
        src_type, cat, tier, _ = classify_fireflies_meeting(title)
        assert tier == "onr_dev", f"Expected onr_dev for {title}, got {tier}"
        assert cat == "onr-meeting"
        assert src_type == "meeting_transcript"

    for ec_title in ("ONM EC Meeting", "EC"):
        src_type, cat, tier, _ = classify_fireflies_meeting(ec_title)
        assert tier == "ec"
        assert cat == "ec-meeting"
        assert src_type == "ec_transcript"

    _, cat, tier, tagged_by = classify_fireflies_meeting("Private 1:1 Coffee Chat")
    assert tier == "ec"
    assert cat == "uncategorized"
    assert tagged_by == "fireflies:auto_default_ec"

    overrides = {"rec123": FirefliesOverride(audience_tier="onr_dev", category_tag="onr-meeting")}
    _, cat, tier, tagged_by = classify_fireflies_meeting("Private 1:1", "rec123", overrides)
    assert tier == "onr_dev"
    assert tagged_by == "fireflies:manual_override"


def test_onr_dev_role_and_get_user_max_tier(monkeypatch):
    assert 1581923303592038492 in config.OPERATION_ROLES["onr_dev"]

    onr_role = MagicMock(spec=discord.Role)
    onr_role.id = 1581923303592038492
    onr_member = MagicMock(spec=discord.Member)
    onr_member.guild_permissions.administrator = False
    onr_member.roles = [onr_role]

    ec_role = MagicMock(spec=discord.Role)
    ec_role.id = 777777
    ec_member = MagicMock(spec=discord.Member)
    ec_member.guild_permissions.administrator = False
    ec_member.roles = [ec_role]

    monkeypatch.setitem(config.OPERATION_ROLES, "ec_admin", [777777])

    dm_user = MagicMock(spec=discord.User)
    dm_user.id = 42
    guild = MagicMock(spec=discord.Guild)
    guild.get_member.return_value = onr_member
    client = MagicMock()
    client.get_guild.return_value = guild

    inter_onr = MagicMock(user=dm_user, client=client)
    assert get_user_max_tier(inter_onr) == "onr_dev"

    inter_ec = MagicMock(user=ec_member, client=client)
    assert get_user_max_tier(inter_ec) == "ec"


def test_context_library_tier_isolation_and_reload(isolated_library):
    lib1 = ContextLibrary()
    with lib1.batch():
        lib1.add_or_update("doc:pub", title="Public", date="2026-11-01", source_type="meeting_transcript", category_tag="pub", audience_tier="public")
        lib1.add_or_update("doc:vol", title="Volunteer", date="2026-11-02", source_type="meeting_transcript", category_tag="vol", audience_tier="volunteer")
        lib1.add_or_update("doc:onr", title="ONR", date="2026-11-03", source_type="meeting_transcript", category_tag="onr-meeting", audience_tier="onr_dev")
        lib1.add_or_update("doc:ec", title="EC", date="2026-11-04", source_type="ec_transcript", category_tag="ec-meeting", audience_tier="ec")

    ContextLibrary._instance = None
    lib2 = ContextLibrary()
    assert [e.id for e in lib2.query(max_tier="onr_dev")] == ["doc:onr", "doc:vol", "doc:pub"]
    assert [e.id for e in lib2.query(max_tier="ec")] == ["doc:ec", "doc:onr", "doc:vol", "doc:pub"]

    lib1.add_or_update("doc:ec2", title="EC2", date="2026-11-05", source_type="ec_transcript", category_tag="ec-meeting", audience_tier="ec")
    assert lib2.get("doc:ec2") is not None


def test_build_bundle_enforces_onr_dev_boundary_and_glossary_redaction(isolated_library):
    meta_dir = Path(config.META_DIR)
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "entity_glossary.json").write_text(
        json.dumps({
            "known_non_persons": {"ONM": {"acronyms": ["ONM"]}},
            "alice": {
                "canonical_name": "Alice Smith",
                "discord_handles": ["alice"],
                "notes": "SECRET_EC_NOTE",
                "verification_token": "ONM-VERIFY-SECRET",
                "verification_status": "pending_challenge",
            },
        }),
        encoding="utf-8",
    )

    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    ff_fmt.mkdir(parents=True, exist_ok=True)
    onr_txt = ff_fmt / "2026-11-25_ONR_id1.txt"
    ec_txt = ff_fmt / "2026-11-28_EC_id2.txt"
    onr_txt.write_text("ONR_PARTNER_CONTENT", encoding="utf-8")
    ec_txt.write_text("SECRET_EC_BUDGET_CONTENT", encoding="utf-8")

    lead_dir = Path(config.DISCORD_LOGS_DIR) / "leadership"
    lead_dir.mkdir(parents=True, exist_ok=True)
    lead_txt = lead_dir / "2026-11.txt"
    lead_txt.write_text("SECRET_LEADERSHIP_CHAT", encoding="utf-8")

    rev_dir = Path(config.DISCORD_LOGS_DIR) / "research-reviewers"
    rev_dir.mkdir(parents=True, exist_ok=True)
    rev_txt = rev_dir / "2026-11.txt"
    rev_txt.write_text("ONR_REVIEWER_CHAT", encoding="utf-8")

    lib = ContextLibrary()
    with lib.batch():
        lib.add_or_update("fireflies:id1", title="ONR Weekly", date="2026-11-25", source_type="meeting_transcript", category_tag="onr-meeting", source_path=str(onr_txt), audience_tier="onr_dev")
        lib.add_or_update("fireflies:id2", title="EC Meeting", date="2026-11-28", source_type="ec_transcript", category_tag="ec-meeting", source_path=str(ec_txt), audience_tier="ec")
        lib.add_or_update("discord:leadership:2026-11", title="Leadership", date="2026-11-01", source_type="discord_history", category_tag="leadership", source_path=str(lead_txt), audience_tier="ec")
        lib.add_or_update("discord:research-reviewers:2026-11", title="Reviewers", date="2026-11-01", source_type="discord_history", category_tag="research-reviewers", source_path=str(rev_txt), audience_tier="onr_dev")

    req = ContextBuildRequest(profile="full", max_tier="onr_dev", github="")
    with patch("context_engine.builder.search_issues", AsyncMock(return_value=[])):
        bundle_str, out_path, _ = asyncio.run(build_bundle(req, "@tester", lib))

    assert "onm_context_onr_dev_" in out_path
    assert "ONR_PARTNER_CONTENT" in bundle_str
    assert "ONR_REVIEWER_CHAT" in bundle_str
    assert "SECRET_EC_BUDGET_CONTENT" not in bundle_str
    assert "SECRET_LEADERSHIP_CHAT" not in bundle_str
    assert "SECRET_EC_NOTE" not in bundle_str
    assert "ONM-VERIFY-SECRET" not in bundle_str


def test_summarize_stale_transcripts_does_not_leak_ec_guide(isolated_library):
    meta_dir = Path(config.META_DIR)
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "guide_context.md").write_text("TOP_SECRET_EC_GOVERNANCE_THREAD", encoding="utf-8")
    (meta_dir / "entity_glossary.json").write_text(
        json.dumps({"alice": {"canonical_name": "Alice", "notes": "PRIVATE_NOTE"}}), encoding="utf-8"
    )

    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    ff_fmt.mkdir(parents=True, exist_ok=True)
    onr_txt = ff_fmt / "2026-11-25_ONR_id1.txt"
    onr_txt.write_text("A" * 6000, encoding="utf-8")

    lib = ContextLibrary()
    lib.add_or_update("fireflies:id1", title="ONR Weekly", date="2026-11-25", source_type="meeting_transcript", category_tag="onr-meeting", source_path=str(onr_txt), audience_tier="onr_dev")

    captured = []

    async def fake_route(req):
        captured.append(req.system)
        return MagicMock(content='{"markdown_summary": "Clean summary"}', model_used="mock")

    with patch("pipeline.summarize.transcript.route_with_retry", side_effect=fake_route):
        count = asyncio.run(summarize_stale_transcripts(lib))

    assert count == 1
    assert "TOP_SECRET_EC_GOVERNANCE_THREAD" not in captured[0]
    assert "PRIVATE_NOTE" not in captured[0]
    assert "Alice" in captured[0]


def test_prune_candidates_and_execution_safety(isolated_library):
    raw_dir = Path(config.FIREFLIES_RAW_DIR)
    fmt_dir = Path(config.FIREFLIES_FMT_DIR)
    raw_dir.mkdir(parents=True, exist_ok=True)
    fmt_dir.mkdir(parents=True, exist_ok=True)

    valid_id = "id_valid"
    empty_id = "id_empty"
    unindexed_id = "id_unindexed"

    valid_sentences = [{"text": "Hello team, this is a full verified meeting transcript with enough text."}]
    unindexed_sentences = [{"text": "World meeting discussion with plenty of text for verification checks."}]

    for rid, sentences in [(valid_id, valid_sentences), (empty_id, []), (unindexed_id, unindexed_sentences)]:
        (raw_dir / f"{rid}.json").write_text(json.dumps({"id": rid, "sentences": sentences}), encoding="utf-8")
        (fmt_dir / f"2026-10-01_Meeting_{rid}.txt").write_text(f"Transcript {rid}", encoding="utf-8")

    lib = ContextLibrary()
    lib.add_or_update(
        f"fireflies:{valid_id}",
        title="Valid Meeting",
        date="2026-10-01",
        source_type="meeting_transcript",
        category_tag="onr-meeting",
        external_id=valid_id,
        source_path=str(fmt_dir / f"2026-10-01_Meeting_{valid_id}.txt"),
        content_hash=hash_of(fmt_dir / f"2026-10-01_Meeting_{valid_id}.txt"),
        audience_tier="onr_dev",
    )
    lib.add_or_update(
        f"fireflies:{empty_id}",
        title="Empty Meeting",
        date="2026-10-02",
        source_type="meeting_transcript",
        category_tag="ec-meeting",
        external_id=empty_id,
        source_path=str(fmt_dir / f"2026-10-01_Meeting_{empty_id}.txt"),
        content_hash=hash_of(fmt_dir / f"2026-10-01_Meeting_{empty_id}.txt"),
        audience_tier="ec",
    )

    stubs = [
        {"id": valid_id, "title": "Valid Meeting", "dateString": "2026-10-01T10:00:00Z", "duration": 42.5},
        {"id": empty_id, "title": "Empty Meeting", "dateString": "2026-10-02T10:00:00Z", "duration": 30.0},
        {"id": unindexed_id, "title": "Unindexed", "dateString": "2026-10-03T10:00:00Z", "duration": 15.0},
    ]

    with patch("pipeline.ingest.fireflies.fetch_all_meeting_stubs", AsyncMock(return_value=stubs)):
        candidates = asyncio.run(list_prune_candidates(lib=lib))
    assert [c.recording_id for c in candidates] == [valid_id]

    with patch("pipeline.ingest.fireflies._graphql_request", AsyncMock(return_value={"deleteTranscript": {"id": valid_id, "duration": 42.5}})) as mock_gql, \
         patch("pipeline.ingest.fireflies.asyncio.sleep", AsyncMock()):
        res = asyncio.run(prune_recordings([valid_id, empty_id, unindexed_id], lib=lib))

    assert res.deleted_ids == [valid_id]
    assert res.freed_minutes == 42.5
    assert len(res.skipped) == 2
    assert mock_gql.await_count == 1


def test_sync_all_sources_reconciliation_and_tiers(isolated_library):
    ec_dir = Path(config.EC_MEETINGS_DIR)
    ff_raw = Path(config.FIREFLIES_RAW_DIR)
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    drafts_tr = Path(config.DRAFTS_RESEARCH_TRANSCRIPTS_DIR)
    disc_lead = Path(config.DISCORD_LOGS_DIR) / "leadership"
    disc_rev = Path(config.DISCORD_LOGS_DIR) / "research-reviewers"
    meta_dir = Path(config.META_DIR)

    for d in (ec_dir, ff_raw, ff_fmt, drafts_tr, disc_lead, disc_rev, meta_dir):
        d.mkdir(parents=True, exist_ok=True)

    (ec_dir / "2026-07-18.txt").write_text("old copy", encoding="utf-8")
    (ec_dir / "2026-10-31.txt").write_text("unique ec meeting", encoding="utf-8")
    (drafts_tr / "Oct-2-Strathclyde.txt").write_text("old onr copy", encoding="utf-8")
    (drafts_tr / "Oct-24 Jonathan Starr.txt").write_text("unique onr call", encoding="utf-8")
    (meta_dir / "reconciled_transcripts.json").write_text(
        json.dumps({
            "superseded_ec_meetings": ["2026-07-18.txt"],
            "superseded_drafts_transcripts": ["Oct-2-Strathclyde.txt"],
        }),
        encoding="utf-8",
    )

    (ff_raw / "ff1.json").write_text(
        json.dumps({
            "id": "ff1",
            "title": "ONR Weekly Discussion",
            "dateString": "2026-11-25T10:00:00Z",
            "sentences": [{"text": "Hi everyone, welcome to this week's ONR infrastructure call."}],
        }),
        encoding="utf-8",
    )
    (ff_fmt / "2026-11-25_ONR_Weekly_ff1.txt").write_text("formatted onr", encoding="utf-8")

    (disc_lead / "2026-11.txt").write_text("*No messages found for this period.*", encoding="utf-8")
    (disc_rev / "2026-11.txt").write_text("[2026-11-01 10:00] Alice: Check paper", encoding="utf-8")

    sync_all_sources()
    lib = ContextLibrary()

    assert lib.get("ec:2026-07-18") is None
    assert lib.get("ec:2026-10-31").audience_tier == "ec"
    assert lib.get("fireflies:ff1").audience_tier == "onr_dev"
    assert lib.get("onr_transcript:oct-24_jonathan_starr").audience_tier == "onr_dev"
    assert lib.get("onr_transcript:oct-2-strathclyde") is None
    assert lib.get("discord:leadership:2026-11") is None
    assert lib.get("discord:research-reviewers:2026-11").audience_tier == "onr_dev"
