import asyncio
from types import SimpleNamespace

import pytest

import config
from context_engine.builder import _build_agenda_briefing_xml
from context_engine.library_index import ContextLibrary
from context_engine.sources.github_source import fetch_github_content
from models.library import max_tier_rank
from ops.build_library_bundle import compute_share_receipt


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    for key in ("LIBRARY_BASE_DIR", "META_DIR", "STATE_DIR"):
        monkeypatch.setattr(config, key, str(tmp_path))
    ContextLibrary._instance = None
    library = ContextLibrary()
    for tier in ("public", "volunteer", "ec"):
        library.add_or_update(
            f"doc:{tier}", title=tier, date="2026-12-01", source_type="meeting_transcript",
            category_tag="x", source_path="", content_hash=tier, audience_tier=tier,
        )
    yield library
    ContextLibrary._instance = None


@pytest.mark.parametrize("bad", ["volunteers", "onr-dev", "", "admin"])
def test_unknown_max_tier_is_rejected_instead_of_returning_ec_documents(lib, bad):
    with pytest.raises(ValueError):
        lib.query(max_tier=bad)


def test_aliases_and_case_are_normalised(lib):
    assert sorted(e.id for e in lib.query(max_tier="Volunteer")) == ["doc:public", "doc:volunteer"]
    assert "doc:ec" in {e.id for e in lib.query(max_tier="core_leadership")}


def test_none_still_means_unfiltered(lib):
    assert len(lib.query(max_tier=None)) == 3


def test_max_tier_rank_orders_tiers():
    assert max_tier_rank("public") < max_tier_rank("volunteer") < max_tier_rank("onr_dev") < max_tier_rank("ec")


@pytest.mark.parametrize("bad", ["volunteers", "onr-dev", ""])
def test_github_source_rejects_unknown_max_tier(monkeypatch, bad):
    monkeypatch.setattr(config, "GITHUB_REPOS", [])
    with pytest.raises(ValueError):
        asyncio.run(fetch_github_content("all", "docs", None, max_tier=bad))


def test_github_source_normalises_max_tier(monkeypatch):
    repos = [SimpleNamespace(key=t, owner="o", repo=t, modes=[], audience_tier=t) for t in ("public", "volunteer", "ec")]
    monkeypatch.setattr(config, "GITHUB_REPOS", repos)
    _, count = asyncio.run(fetch_github_content("all", "docs", None, max_tier="Volunteer"))
    assert count == 2


def test_share_audit_receipt_rejects_unknown_max_tier(lib):
    with pytest.raises(ValueError):
        compute_share_receipt(
            preset_name="x", max_tier="volunteers", shareable=True, xml_str="<x />", md_str=None,
            lib=lib, written_files=[], primary_bytes=0,
        )


@pytest.mark.parametrize("alias", ["ec", "core_leadership", "EC"])
def test_agenda_anchor_is_the_last_leadership_meeting_for_every_ec_alias(lib, alias):
    lib.add_or_update(
        "ec:last", title="Leadership", date="2026-11-15", source_type="ec_transcript",
        category_tag="x", source_path="", content_hash="ec-last", audience_tier="ec",
    )
    assert 'anchor_date="2026-11-15"' in _build_agenda_briefing_xml(lib, alias)
