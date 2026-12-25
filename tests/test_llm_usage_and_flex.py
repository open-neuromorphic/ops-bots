import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

import config
from models.requests import LLMRequest
from services import llm
from services.llm_usage import (
    estimate_cost_usd,
    model_quality_rank,
    parse_model_info,
    summarize_monthly_usage,
)


class _FakeResp:
    def __init__(self, status: int, json_data=None, text_data: str = "", headers=None):
        self.status = status
        self._json = json_data or {}
        self._text = text_data
        self.headers = headers or {}

    async def json(self):
        return self._json

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def test_parse_model_info_ranks_and_flex_pricing():
    assert parse_model_info("gemini (gemini-3.8-flash, thinking=high)") == ("gemini-3.8-flash", "high", "standard")
    assert parse_model_info("gemini (gemini-4-neon, thinking=medium, tier=flex)") == ("gemini-4-neon", "medium", "flex")
    assert parse_model_info("llama.cpp (local)") == ("llama.cpp", None, "local")
    assert parse_model_info("bypass (low-volume raw log)") == ("bypass", None, "bypass")
    assert parse_model_info(None) == ("unknown", None, "unknown")

    assert model_quality_rank("gemini-4-neon", "medium") > model_quality_rank("gemini-4-hydrogen", "high")
    assert model_quality_rank("gemini-4-hydrogen", "medium") > model_quality_rank("gemini-3.8-flash", "high")
    assert model_quality_rank("gemini-3.8-flash", "high") > model_quality_rank("llama.cpp", None)

    assert estimate_cost_usd("gemini-4-neon", 100_000, 10_000, "standard") == pytest.approx(0.45)
    assert estimate_cost_usd("gemini-4-neon", 100_000, 10_000, "flex") == pytest.approx(0.225)
    assert estimate_cost_usd("gemini-4-hydrogen", 100_000, 10_000, "flex") == pytest.approx(0.1125)


def test_flex_request_uses_exact_override_and_records_monthly_usage(tmp_path, monkeypatch):
    llm.clear_model_cooldowns()
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(config, "LLM_UPGRADE_MONTHLY_BUDGET_USD", 6.0)

    captured = []

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.append((url, json, timeout))
        return _FakeResp(
            200,
            json_data={
                "serviceTier": "flex",
                "candidates": [{"content": {"parts": [{"text": "OK"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 20_000,
                    "candidatesTokenCount": 1_000,
                    "thoughtsTokenCount": 3_000,
                },
            },
        )

    fake_session = MagicMock(post=fake_post)
    req = LLMRequest(
        task_type="strong",
        prompt="Summarize",
        model_override="gemini-4-neon",
        thinking_level="medium",
        service_tier="flex",
        usage_tag="summary_upgrade",
        entry_id="fireflies:ec1",
    )

    with patch("services.llm.get_session", AsyncMock(return_value=fake_session)):
        resp = asyncio.run(llm.route_with_retry(req, max_attempts=1))

    assert len(captured) == 1
    assert "gemini-4-neon" in captured[0][0]
    assert captured[0][1]["serviceTier"] == "flex"
    assert captured[0][1]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "MEDIUM"
    assert captured[0][2].total == 600.0
    assert resp.model_id == "gemini-4-neon"
    assert resp.thinking_level == "medium"
    assert resp.service_tier == "flex"
    assert resp.estimated_cost_usd == pytest.approx(0.06)

    usage = summarize_monthly_usage()
    assert usage["total_calls"] == 1
    assert usage["upgrade_cost_usd"] == pytest.approx(0.06)
    assert usage["upgrade_budget_remaining_usd"] == pytest.approx(5.94)
    assert usage["by_service_tier"]["flex"] == pytest.approx(0.06)


def test_model_override_does_not_silently_fallback_to_weaker_model(tmp_path, monkeypatch):
    llm.clear_model_cooldowns()
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(url)
        return _FakeResp(
            429,
            text_data='{"error": {"code": 429, "message": "GenerateRequestsPerDay exceeded"}}',
        )

    fake_session = MagicMock(post=fake_post)
    req = LLMRequest(
        task_type="strong",
        prompt="Upgrade me",
        model_override="gemini-4-neon",
        thinking_level="medium",
        service_tier="flex",
    )
    with patch("services.llm.get_session", AsyncMock(return_value=fake_session)):
        with pytest.raises(llm.GeminiAPIError):
            asyncio.run(llm.route_with_retry(req, max_attempts=2))

    assert len(calls) == 1
    assert "gemini-4-neon" in calls[0]


def test_route_with_retry_backoff_callback_and_cancellable_sleep(tmp_path, monkeypatch):
    llm.clear_model_cooldowns()
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")

    req = LLMRequest(task_type="strong", prompt="Hi", model_override="gemini-4-neon", service_tier="flex")
    retry_events = []

    async def on_retry(attempt, total, wait_s, err):
        retry_events.append((attempt, total, wait_s, err.status))

    responses = [
        _FakeResp(503, text_data='{"error": {"code": 503, "message": "High demand"}}'),
        _FakeResp(200, json_data={"serviceTier": "flex", "candidates": [{"content": {"parts": [{"text": "OK"}]}}]}),
    ]
    fake_session = MagicMock(post=MagicMock(side_effect=lambda *a, **kw: responses.pop(0)))

    with patch("services.llm.get_session", AsyncMock(return_value=fake_session)), \
         patch("services.llm._sleep_cancellable", AsyncMock(return_value=False)):
        resp = asyncio.run(
            llm.route_with_retry(req, max_attempts=3, backoff_schedule=(20.0, 45.0), retry_cb=on_retry)
        )

    assert resp.content == "OK"
    assert retry_events == [(1, 3, 20.0, 503)]

    async def _test_cancel():
        cancel_ev = asyncio.Event()
        err_session = MagicMock(
            post=MagicMock(return_value=_FakeResp(503, text_data='{"error": {"code": 503, "message": "Busy"}}'))
        )

        async def cancel_soon(attempt, total, wait_s, err):
            cancel_ev.set()

        with patch("services.llm.get_session", AsyncMock(return_value=err_session)):
            with pytest.raises(llm.LLMRequestCancelled):
                await llm.route_with_retry(
                    req, max_attempts=3, backoff_schedule=(30.0,), retry_cb=cancel_soon, cancel_event=cancel_ev
                )

    asyncio.run(_test_cancel())
