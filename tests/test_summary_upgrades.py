import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch
import pytest

import config
from context_engine.library_index import ContextLibrary
from pipeline.summarize.transcript import SUMMARY_PROMPT_VERSION, summarize_single_entry
from pipeline.summarize.upgrade import build_library_inventory, get_entry_detail, upgrade_entries
from services.llm import GeminiAPIError, LLMResponse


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
    meta = tmp_path / "meta"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "entity_glossary.json").write_text("{}", encoding="utf-8")
    (meta / "threads_ledger.json").write_text(
        json.dumps({
            "onr-launch": {
                "title": "ONR Launch",
                "status": "active",
                "summary": "Secret EC launch details",
                "last_updated": "2026-12-01",
                "last_updated_by_run": "seed",
            }
        }),
        encoding="utf-8",
    )
    ContextLibrary._instance = None
    yield tmp_path
    ContextLibrary._instance = None


def test_inventory_classifies_model_prompt_version_current_bypass_and_roi(isolated_env):
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    disc_dir = Path(config.DISCORD_LOGS_DIR) / "social-media"
    sums_dir = Path(config.SUMMARIES_DIR)
    for d in (ff_fmt, disc_dir, sums_dir):
        d.mkdir(parents=True, exist_ok=True)

    ec_src = ff_fmt / "2026-11-28_EC.txt"
    ec_src.write_text("Executive committee discussion details. " * 250, encoding="utf-8")
    ec_v1_src = ff_fmt / "2026-11-26_EC_v1.txt"
    ec_v1_src.write_text("Executive committee prior week discussion. " * 250, encoding="utf-8")
    vol_src = ff_fmt / "2026-11-27_Vol.txt"
    vol_src.write_text("Volunteer roadmap details. " * 250, encoding="utf-8")
    tiny_src = ff_fmt / "2026-11-29_Tiny.txt"
    tiny_src.write_text("Short hello", encoding="utf-8")
    social_src = disc_dir / "2026-11.txt"
    social_src.write_text("Social media coordination post scheduling. " * 250, encoding="utf-8")

    ec_sum = sums_dir / "summary_fireflies_ec1.md"
    ec_sum.write_text("---\nmodel_used: gemini (gemini-3.8-flash, thinking=high)\n---\n\nOld flash", encoding="utf-8")
    ec_v1_sum = sums_dir / "summary_fireflies_ec_v1.md"
    ec_v1_sum.write_text("---\nmodel_used: gemini (gemini-4-neon, thinking=medium)\n---\n\nOld prompt neon", encoding="utf-8")
    vol_sum = sums_dir / "summary_fireflies_vol1.md"
    vol_sum.write_text("---\nmodel_used: gemini (gemini-4-hydrogen, thinking=medium)\nprompt_version: v2\n---\n\nGood", encoding="utf-8")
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
            "fireflies:ec_v1", title="EC Nov 26", date="2026-11-26", source_type="ec_transcript",
            category_tag="ec-meeting", source_path=str(ec_v1_src), content_hash="h4",
            summary_path=str(ec_v1_sum), summary_source_hash="h4",
            summary_model="gemini (gemini-4-neon, thinking=medium)", audience_tier="ec",
        )
        lib.add_or_update(
            "fireflies:vol1", title="Volunteer Sync", date="2026-11-27", source_type="meeting_transcript",
            category_tag="volunteer-meeting", source_path=str(vol_src), content_hash="h2",
            summary_path=str(vol_sum), summary_source_hash="h2",
            summary_model="gemini (gemini-4-hydrogen, thinking=medium)",
            summary_prompt_version=SUMMARY_PROMPT_VERSION, audience_tier="volunteer",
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
    assert inv["counts"] == {"total": 5, "missing": 0, "stale": 0, "upgradeable": 2, "current": 2, "bypass": 1}

    by_id = {row["id"]: row for row in inv["items"]}
    assert by_id["fireflies:ec1"]["upgrade_reason"] == "model+prompt"
    assert by_id["fireflies:ec_v1"]["status"] == "upgradeable"
    assert by_id["fireflies:ec_v1"]["upgrade_reason"] == "prompt"
    assert by_id["fireflies:vol1"]["status"] == "current"
    assert by_id["fireflies:tiny"]["status"] == "bypass"


def test_v2_prompt_injects_threads_only_for_ec_and_specializes_by_session(isolated_env):
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    ff_fmt.mkdir(parents=True, exist_ok=True)
    ec_src = ff_fmt / "ec.txt"
    onr_src = ff_fmt / "onr.txt"
    ec_src.write_text("Executive governance content. " * 250, encoding="utf-8")
    onr_src.write_text("External research partner call. " * 250, encoding="utf-8")

    lib = ContextLibrary()
    lib.add_or_update("fireflies:ec", title="EC", date="2026-12-01", source_type="ec_transcript", category_tag="ec-meeting", source_path=str(ec_src), audience_tier="ec")
    lib.add_or_update("fireflies:onr", title="ONR", date="2026-12-02", source_type="meeting_transcript", category_tag="onr-meeting", source_path=str(onr_src), audience_tier="onr_dev")

    seen = {}

    async def fake_route(req):
        seen[req.entry_id] = req.system
        return LLMResponse(content=json.dumps({"markdown_summary": "## Executive Snapshot\nOK"}), model_used="gemini (gemini-4-neon, thinking=medium)", model_id="gemini-4-neon")

    with patch("pipeline.summarize.transcript.route_with_retry", side_effect=fake_route):
        asyncio.run(summarize_single_entry(lib, lib.get("fireflies:ec")))
        asyncio.run(summarize_single_entry(lib, lib.get("fireflies:onr")))

    assert "onr-launch" in seen["fireflies:ec"]
    assert "Action Items & Commitments" in seen["fireflies:ec"]
    assert "Executive Committee (EC)" in seen["fireflies:ec"]
    assert "onr-launch" not in seen["fireflies:onr"]
    assert "Secret EC launch details" not in seen["fireflies:onr"]
    assert "external partner collaboration call" in seen["fireflies:onr"]
    assert lib.get("fireflies:ec").summary_prompt_version == SUMMARY_PROMPT_VERSION


def test_upgrade_archives_history_diff_budget_and_flex_requeue_recovery(isolated_env, monkeypatch):
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    sums_dir = Path(config.SUMMARIES_DIR)
    ff_fmt.mkdir(parents=True, exist_ok=True)
    sums_dir.mkdir(parents=True, exist_ok=True)

    ec1_src = ff_fmt / "2026-11-28_EC.txt"
    ec2_src = ff_fmt / "2026-11-21_EC.txt"
    ec1_src.write_text("Executive committee discussion details. " * 250, encoding="utf-8")
    ec2_src.write_text("Executive committee earlier discussion. " * 250, encoding="utf-8")
    old_sum = sums_dir / "summary_fireflies_ec1.md"
    old_sum.write_text("---\nmodel_used: gemini (gemini-3.8-flash, thinking=high)\n---\n\n- Old flash summary", encoding="utf-8")

    lib = ContextLibrary()
    lib.add_or_update(
        "fireflies:ec1", title="EC Nov 28", date="2026-11-28", source_type="ec_transcript",
        category_tag="ec-meeting", source_path=str(ec1_src), content_hash="h1",
        summary_path=str(old_sum), summary_source_hash="h1",
        summary_model="gemini (gemini-3.8-flash, thinking=high)", audience_tier="ec",
    )
    lib.add_or_update(
        "fireflies:ec2", title="EC Nov 21", date="2026-11-21", source_type="ec_transcript",
        category_tag="ec-meeting", source_path=str(ec2_src), audience_tier="ec",
    )

    attempts = {"fireflies:ec1": 0, "fireflies:ec2": 0}
    events = []

    async def on_evt(evt):
        events.append(evt)

    async def flaky_flex_route(req, **kwargs):
        attempts[req.entry_id] += 1
        if req.entry_id == "fireflies:ec1" and attempts[req.entry_id] == 1:
            raise GeminiAPIError(503, "gemini-4-neon", "High demand")
        return LLMResponse(
            content=json.dumps({"markdown_summary": f"## Decisions & Rationale\n- Rich v2 Neon synthesis for {req.entry_id}"}),
            model_used="gemini (gemini-4-neon, thinking=medium, tier=flex)",
            model_id="gemini-4-neon",
            thinking_level="medium",
            service_tier="flex",
            input_tokens=12_000,
            output_tokens=3_000,
            estimated_cost_usd=0.0405,
        )

    with patch("pipeline.summarize.transcript.route_with_retry", side_effect=flaky_flex_route):
        res = asyncio.run(
            upgrade_entries(
                lib,
                ["fireflies:ec1", "fireflies:ec2"],
                service_tier="flex",
                event_cb=on_evt,
                flex_requeue_cooldown=0.0,
            )
        )

    assert res["upgraded"] == 2
    assert res["failed"] == 0
    assert attempts == {"fireflies:ec1": 2, "fireflies:ec2": 1}
    assert any(e["type"] == "requeue" and e["entry_id"] == "fireflies:ec1" for e in events)
    assert [e["entry_id"] for e in events if e["type"] == "upgraded"] == ["fireflies:ec2", "fireflies:ec1"]

    detail = get_entry_detail(lib, "fireflies:ec1")
    assert detail["summary_prompt_version"] == SUMMARY_PROMPT_VERSION
    assert detail["history"][0]["prompt_version"] == "v1"
    assert "Rich v2 Neon synthesis" in detail["unified_diff"]

    with pytest.raises(ValueError, match="Invalid compare_file"):
        get_entry_detail(lib, "fireflies:ec1", compare_file="../escape.md")

    monkeypatch.setattr(config, "LLM_UPGRADE_MONTHLY_BUDGET_USD", 0.001)
    capped = asyncio.run(upgrade_entries(lib, ["fireflies:ec1"], model_override="gemini-4-carbon", thinking_level="high"))
    assert capped["upgraded"] == 0
    assert capped["stopped_reason"] and "budget_cap_reached" in capped["stopped_reason"]
