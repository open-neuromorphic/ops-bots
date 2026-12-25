import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch
import pytest
from aiohttp.test_utils import TestClient, TestServer

import config
from context_engine.library_index import ContextLibrary
from ops.library_dashboard import create_app
from services.llm import GeminiAPIError, LLMResponse


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCES_DIR", str(tmp_path / "sources"))
    monkeypatch.setattr(config, "FIREFLIES_FMT_DIR", str(tmp_path / "sources" / "fireflies" / "formatted"))
    monkeypatch.setattr(config, "ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(config, "SUMMARIES_DIR", str(tmp_path / "artifacts" / "summaries"))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(config, "LLM_UPGRADE_MONTHLY_BUDGET_USD", 6.0)
    (tmp_path / "meta").mkdir(parents=True, exist_ok=True)
    (tmp_path / "meta" / "entity_glossary.json").write_text("{}", encoding="utf-8")
    ContextLibrary._instance = None
    yield tmp_path
    ContextLibrary._instance = None


def test_dashboard_routes_csrf_upgrade_job_and_bundle_security(isolated_env):
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    sums_dir = Path(config.SUMMARIES_DIR)
    bundles_dir = Path(config.ARTIFACTS_DIR) / "bundles"
    for d in (ff_fmt, sums_dir, bundles_dir):
        d.mkdir(parents=True, exist_ok=True)

    ec_src = ff_fmt / "2026-11-28_EC.txt"
    ec_src.write_text("Executive committee discussion details. " * 250, encoding="utf-8")
    old_sum = sums_dir / "summary_fireflies_ec1.md"
    old_sum.write_text("---\nmodel_used: gemini (gemini-3.8-flash, thinking=high)\n---\n\n- Old line", encoding="utf-8")
    (bundles_dir / "onm_context_ec_20261219.xml").write_text("<onm_context_bundle />", encoding="utf-8")

    lib = ContextLibrary()
    lib.add_or_update(
        "fireflies:ec1", title="EC Nov 28", date="2026-11-28", source_type="ec_transcript",
        category_tag="ec-meeting", source_path=str(ec_src), content_hash="h1",
        summary_path=str(old_sum), summary_source_hash="h1",
        summary_model="gemini (gemini-3.8-flash, thinking=high)", audience_tier="ec",
    )

    fake_resp = LLMResponse(
        content=json.dumps({"markdown_summary": "- Improved Neon line"}),
        model_used="gemini (gemini-4-neon, thinking=medium, tier=flex)",
        model_id="gemini-4-neon",
        thinking_level="medium",
        service_tier="flex",
        input_tokens=10_000,
        output_tokens=2_500,
        estimated_cost_usd=0.0338,
    )

    async def _run():
        app = create_app(csrf_token="tok-secret")
        async with TestClient(TestServer(app)) as client:
            r_idx = await client.get("/")
            assert r_idx.status == 200
            assert "tok-secret" in await r_idx.text()

            r_exp = await client.get("/explorer")
            assert r_exp.status == 200
            assert "ONM Context Bundle Viewer" in await r_exp.text()

            r_inv = await client.get("/api/inventory")
            assert r_inv.status == 200
            inv = await r_inv.json()
            assert inv["counts"]["upgradeable"] == 1
            assert inv["bundles"][0]["filename"] == "onm_context_ec_20261219.xml"

            r_no_csrf = await client.post("/api/estimate", json={"entry_ids": ["fireflies:ec1"]})
            assert r_no_csrf.status == 403

            headers = {"X-ONM-CSRF": "tok-secret"}
            r_est = await client.post("/api/estimate", json={"entry_ids": ["fireflies:ec1"]}, headers=headers)
            assert r_est.status == 200
            assert (await r_est.json())["planned"] == 1

            with patch("pipeline.summarize.transcript.route_with_retry", AsyncMock(return_value=fake_resp)):
                r_up = await client.post("/api/upgrade", json={"entry_ids": ["fireflies:ec1"]}, headers=headers)
                assert r_up.status == 202
                for _ in range(30):
                    r_job = await client.get("/api/job")
                    job = await r_job.json()
                    if job["status"] != "running":
                        break
                    await asyncio.sleep(0.02)

            assert job["status"] == "completed"
            assert job["upgraded_count"] == 1
            assert job["spent_usd"] == pytest.approx(0.0338)
            assert any("OK fireflies:ec1:" in line for line in job["logs"])

            r_det = await client.get("/api/entry", params={"id": "fireflies:ec1"})
            det = await r_det.json()
            assert "Improved Neon line" in det["unified_diff"]

            r_ok_b = await client.get("/api/bundles/onm_context_ec_20261219.xml")
            assert r_ok_b.status == 200
            r_bad_b = await client.get("/api/bundles/not_xml.txt")
            assert r_bad_b.status == 400

    asyncio.run(_run())


def test_dashboard_surfaces_job_error_failed_ids_and_api_probe_diagnosis(isolated_env):
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    ff_fmt.mkdir(parents=True, exist_ok=True)
    ec_src = ff_fmt / "2026-11-28_EC.txt"
    ec_src.write_text("Executive committee discussion details. " * 250, encoding="utf-8")

    lib = ContextLibrary()
    lib.add_or_update(
        "fireflies:ec1", title="EC Nov 28", date="2026-11-28", source_type="ec_transcript",
        category_tag="ec-meeting", source_path=str(ec_src), audience_tier="ec",
    )

    async def fake_probe_call(req, model_override=None, has_fallback=False):
        if model_override == "gemini-4-neon":
            raise GeminiAPIError(429, "gemini-4-neon", "Quota exceeded: limit: 0 on free tier")
        return LLMResponse(
            content="OK",
            model_used="gemini (gemini-4-hydrogen, thinking=low)",
            model_id="gemini-4-hydrogen",
            service_tier=req.service_tier,
        )

    async def _run():
        app = create_app(csrf_token="tok-secret")
        headers = {"X-ONM-CSRF": "tok-secret"}
        async with TestClient(TestServer(app)) as client:
            with patch("ops.library_dashboard._call_gemini", side_effect=fake_probe_call):
                r_probe = await client.post("/api/probe", json={}, headers=headers)
                assert r_probe.status == 200
                data = await r_probe.json()
                assert len(data["probes"]) == 4
                assert "Pro billing credits" in data["diagnosis"]

            err = GeminiAPIError(429, "gemini-4-neon", "Quota exceeded: limit: 0 on free tier")
            with patch("pipeline.summarize.transcript.route_with_retry", AsyncMock(side_effect=err)):
                r_up = await client.post("/api/upgrade", json={"entry_ids": ["fireflies:ec1"]}, headers=headers)
                assert r_up.status == 202
                for _ in range(30):
                    job = await (await client.get("/api/job")).json()
                    if job["status"] != "running":
                        break
                    await asyncio.sleep(0.02)

            assert job["status"] == "failed"
            assert job["failed_ids"] == ["fireflies:ec1"]
            assert "limit: 0 on free tier" in job["error"]
            assert any("FAILED fireflies:ec1" in line for line in job["logs"])

    asyncio.run(_run())
