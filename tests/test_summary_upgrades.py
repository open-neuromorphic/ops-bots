import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch
import pytest

import config
from context_engine.library_index import ContextLibrary
from pipeline.summarize.upgrade import build_library_inventory, get_entry_detail, upgrade_entries
from services.llm import LLMResponse


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCES_DIR", str(tmp_path / "sources"))
    monkeypatch.setattr(config, "FIREFLIES_FMT_DIR", str(tmp_path / "sources" / "fireflies" / "formatted"))
    monkeypatch.setattr(config, "DISCORD_LOGS_DIR", str(tmp_path / "sources" / "discord"))
    monkeypatch.setattr(config, "ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(config, "SUMMARIES_DIR", str(tmp_path / "artifacts" / "summaries"))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(config, "LLM_UPGRADE_MONTHLY_BUDGET_USD", 6.0)
    (tmp_path / "meta").mkdir(parents=True, exist_ok=True)
    (tmp_path / "meta" / "entity_glossary.json").write_text("{}", encoding="utf-8")
    ContextLibrary._instance = None
    yield tmp_path
    ContextLibrary._instance = None


def test_inventory_classifies_upgradeable_current_bypass_and_roi(isolated_env):
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    disc_dir = Path(config.DISCORD_LOGS_DIR) / "social-media"
    sums_dir = Path(config.SUMMARIES_DIR)
    for d in (ff_fmt, disc_dir, sums_dir):
        d.mkdir(parents=True, exist_ok=True)

    ec_src = ff_fmt / "2026-11-28_EC.txt"
    ec_src.write_text("Executive committee discussion details. " * 250, encoding="utf-8")
    vol_src = ff_fmt / "2026-11-27_Vol.txt"
    vol_src.write_text("Volunteer roadmap details. " * 250, encoding="utf-8")
    tiny_src = ff_fmt / "2026-11-29_Tiny.txt"
    tiny_src.write_text("Short hello", encoding="utf-8")
    social_src = disc_dir / "2026-11.txt"
    social_src.write_text("Social media coordination post scheduling. " * 250, encoding="utf-8")

    ec_sum = sums_dir / "summary_fireflies_ec1.md"
    ec_sum.write_text("---\nmodel_used: gemini (gemini-3.8-flash, thinking=high)\n---\n\nOld flash", encoding="utf-8")
    vol_sum = sums_dir / "summary_fireflies_vol1.md"
    vol_sum.write_text("---\nmodel_used: gemini (gemini-4-hydrogen, thinking=medium, tier=flex)\n---\n\nGood", encoding="utf-8")
    soc_sum = sums_dir / "summary_discord_social-media_2026-11.md"
    soc_sum.write_text("---\nmodel_used: llama.cpp (local)\n---\n\nSkipped cat", encoding="utf-8")

    lib = ContextLibrary()
    with lib.batch():
        lib.add_or_update(
            "fireflies:ec1", title="EC Nov 28", date="2026-11-28", source_type="ec_transcript",
            category_tag="ec-meeting", source_path=str(ec_src), content_hash="h1",
            summary_path=str(ec_sum), summary_source_hash="h1",
            summary_model="gemini (gemini-3.8-flash, thinking=high)", audience_tier="ec",
        )
        lib.add_or_update(
            "fireflies:vol1", title="Volunteer Sync", date="2026-11-27", source_type="meeting_transcript",
            category_tag="volunteer-meeting", source_path=str(vol_src), content_hash="h2",
            summary_path=str(vol_sum), summary_source_hash="h2",
            summary_model="gemini (gemini-4-hydrogen, thinking=medium, tier=flex)", audience_tier="volunteer",
        )
        lib.add_or_update(
            "fireflies:tiny", title="Tiny Note", date="2026-11-29", source_type="meeting_transcript",
            category_tag="volunteer-meeting", source_path=str(tiny_src), audience_tier="volunteer",
        )
        lib.add_or_update(
            "discord:social-media:2026-11", title="Social Nov", date="2026-11-01", source_type="discord_history",
            category_tag="social-media", source_path=str(social_src), content_hash="h3",
            summary_path=str(soc_sum), summary_source_hash="h3",
            summary_model="llama.cpp (local)", audience_tier="volunteer",
        )

    inv = build_library_inventory(lib)
    assert inv["counts"] == {"total": 4, "missing": 0, "stale": 0, "upgradeable": 1, "current": 2, "bypass": 1}

    by_id = {row["id"]: row for row in inv["items"]}
    assert by_id["fireflies:ec1"]["status"] == "upgradeable"
    assert by_id["fireflies:ec1"]["target_model"] == "gemini-4-neon"
    assert by_id["fireflies:ec1"]["roi_score"] > by_id["fireflies:vol1"]["roi_score"]
    assert by_id["fireflies:vol1"]["status"] == "current"
    assert by_id["discord:social-media:2026-11"]["status"] == "current"
    assert by_id["fireflies:tiny"]["status"] == "bypass"


def test_upgrade_archives_history_produces_diff_blocks_traversal_and_enforces_budget(isolated_env, monkeypatch):
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    sums_dir = Path(config.SUMMARIES_DIR)
    ff_fmt.mkdir(parents=True, exist_ok=True)
    sums_dir.mkdir(parents=True, exist_ok=True)

    ec_src = ff_fmt / "2026-11-28_EC.txt"
    ec_src.write_text("Executive committee discussion details. " * 250, encoding="utf-8")
    old_sum = sums_dir / "summary_fireflies_ec1.md"
    old_sum.write_text(
        "---\ndate_generated: 2026-11-28T12:00:00+00:00\nmodel_used: gemini (gemini-3.8-flash, thinking=high)\n---\n\n"
        "## Decisions\n- Old flash summary",
        encoding="utf-8",
    )

    lib = ContextLibrary()
    lib.add_or_update(
        "fireflies:ec1", title="EC Nov 28", date="2026-11-28", source_type="ec_transcript",
        category_tag="ec-meeting", source_path=str(ec_src), content_hash="h1",
        summary_path=str(old_sum), summary_source_hash="h1",
        summary_model="gemini (gemini-3.8-flash, thinking=high)", audience_tier="ec",
    )

    plan = asyncio.run(upgrade_entries(lib, ["fireflies:ec1"], dry_run=True))
    assert plan["planned"] == 1
    assert plan["upgraded"] == 0
    assert plan["results"][0]["model"] == "gemini-4-neon"

    fake_resp = LLMResponse(
        content=json.dumps({"markdown_summary": "## Decisions\n- Rich Neon synthesis with clearer attribution"}),
        model_used="gemini (gemini-4-neon, thinking=medium, tier=flex)",
        model_id="gemini-4-neon",
        thinking_level="medium",
        service_tier="flex",
        input_tokens=12_000,
        output_tokens=3_000,
        estimated_cost_usd=0.0405,
    )

    with patch("pipeline.summarize.transcript.route_with_retry", AsyncMock(return_value=fake_resp)) as mock_route:
        res = asyncio.run(upgrade_entries(lib, ["fireflies:ec1"]))

    assert res["upgraded"] == 1
    sent_req = mock_route.await_args.args[0]
    assert sent_req.model_override == "gemini-4-neon"
    assert sent_req.thinking_level == "medium"
    assert sent_req.service_tier == "flex"
    assert sent_req.usage_tag == "summary_upgrade"

    updated = lib.get("fireflies:ec1")
    assert updated.summary_model_id == "gemini-4-neon"
    assert updated.summary_service_tier == "flex"
    assert updated.summary_cost_usd == pytest.approx(0.0405)
    assert updated.summary_history_count == 1

    detail = get_entry_detail(lib, "fireflies:ec1")
    assert len(detail["history"]) == 1
    assert detail["history"][0]["model_used"] == "gemini (gemini-3.8-flash, thinking=high)"
    assert "- Old flash summary" in detail["unified_diff"]
    assert "+- Rich Neon synthesis with clearer attribution" in detail["unified_diff"]

    with pytest.raises(ValueError, match="Invalid compare_file"):
        get_entry_detail(lib, "fireflies:ec1", compare_file="../escape.md")

    monkeypatch.setattr(config, "LLM_UPGRADE_MONTHLY_BUDGET_USD", 0.001)
    capped = asyncio.run(upgrade_entries(lib, ["fireflies:ec1"], model_override="gemini-4-carbon", thinking_level="high"))
    assert capped["upgraded"] == 0
    assert capped["stopped_reason"] and "budget_cap_reached" in capped["stopped_reason"]
