import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import aiohttp
import pytest

import config
from models.requests import LLMRequest
from services import llm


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


def test_resolve_thinking_level_clamps_safely_per_model(monkeypatch):
    monkeypatch.setattr(config, "LLM_STRONG_THINKING_LEVEL", "xhigh")
    monkeypatch.setattr(config, "LLM_FAST_THINKING_LEVEL", "minimal")

    assert llm.resolve_thinking_level("gemini-4-hydrogen", None, "strong") == "XHIGH"
    assert llm.resolve_thinking_level("gemini-4-hydrogen", "minimal", "fast") == "LOW"
    assert llm.resolve_thinking_level("gemini-3.8-flash", None, "strong") == "HIGH"
    assert llm.resolve_thinking_level("gemini-3.8-flash", "xhigh", "strong") == "HIGH"
    assert llm.resolve_thinking_level("gemini-3.8-flash", "minimal", "fast") == "LOW"
    assert llm.resolve_thinking_level("gemini-3.5-flash-lite", None, "fast") == "MINIMAL"
    assert llm.resolve_thinking_level("gemini-3.5-flash-lite", "xhigh", "strong") == "HIGH"


def test_strong_task_routes_directly_to_gemini_even_when_llama_is_up(monkeypatch):
    llm.clear_model_cooldowns()
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(config, "LLM_STRONG_MODEL", "gemini-4-hydrogen")

    llama_mock = AsyncMock(return_value=llm.LLMResponse(content="local", model_used="llama.cpp (local)"))
    gemini_mock = AsyncMock(return_value=llm.LLMResponse(content="cloud", model_used="gemini (gemini-4-hydrogen, thinking=xhigh)"))

    with patch("services.llm._call_llama", llama_mock), \
         patch("services.llm._call_gemini_with_fallback", gemini_mock):
        strong_resp = asyncio.run(llm.route(LLMRequest(task_type="strong", prompt="Summarize")))
        assert strong_resp.content == "cloud"
        llama_mock.assert_not_awaited()
        gemini_mock.assert_awaited_once()

        fast_resp = asyncio.run(llm.route(LLMRequest(task_type="fast", prompt="Format")))
        assert fast_resp.content == "local"
        llama_mock.assert_awaited_once()
    llm.clear_model_cooldowns()


def test_gemini_fallback_from_hydrogen_quota_to_38_flash_and_ignores_thought_parts(monkeypatch):
    llm.clear_model_cooldowns()
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(config, "LLM_STRONG_MODEL", "gemini-4-hydrogen")
    monkeypatch.setattr(config, "LLM_STRONG_FALLBACK_MODEL", "gemini-3.8-flash")
    monkeypatch.setattr(config, "LLM_EXTRA_FALLBACK_MODELS", "gemini-3.6-flash,gemini-3.5-flash-lite")
    monkeypatch.setattr(config, "LLM_STRONG_THINKING_LEVEL", "xhigh")

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append((url, json, timeout))
        if "gemini-4-hydrogen" in url:
            return _FakeResp(
                429,
                text_data='{"error": {"code": 429, "message": "GenerateRequestsPerDayPerProjectPerModel exceeded"}}',
                headers={"Retry-After": "10"},
            )
        return _FakeResp(
            200,
            json_data={
                "candidates": [{
                    "content": {
                        "parts": [
                            {"thought": True, "text": "Internal scratchpad"},
                            {"text": '{"ok": true}'},
                        ]
                    },
                    "finishReason": "STOP",
                }],
                "usageMetadata": {
                    "promptTokenCount": 120,
                    "candidatesTokenCount": 15,
                    "thoughtsTokenCount": 80,
                },
            },
        )

    fake_session = MagicMock()
    fake_session.post = fake_post

    req = LLMRequest(
        task_type="strong",
        prompt="Hello",
        multimodal_data=[{"mime_type": "image/png", "data": "abc"}],
        timeout_seconds=25.0,
    )

    with patch("services.llm.get_session", AsyncMock(return_value=fake_session)):
        resp = asyncio.run(llm.route_with_retry(req, max_attempts=2))

    assert len(calls) == 2
    assert "gemini-4-hydrogen" in calls[0][0]
    assert calls[0][1]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "XHIGH"
    assert calls[0][2].total == 25.0
    assert "gemini-3.8-flash" in calls[1][0]
    assert calls[1][1]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"
    assert "maxOutputTokens" not in calls[1][1]["generationConfig"]
    assert resp.content == '{"ok": true}'
    assert "gemini-3.8-flash" in resp.model_used
    assert resp.input_tokens == 120
    assert resp.output_tokens == 95

    calls.clear()
    with patch("services.llm.get_session", AsyncMock(return_value=fake_session)):
        resp2 = asyncio.run(llm.route_with_retry(req, max_attempts=2))
    assert len(calls) == 1
    assert "gemini-3.8-flash" in calls[0][0]
    assert resp2.content == '{"ok": true}'
    llm.clear_model_cooldowns()


def test_hydrogen_503_xhigh_steps_down_to_high_then_falls_back_to_36_flash(monkeypatch):
    llm.clear_model_cooldowns()
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(config, "LLM_STRONG_MODEL", "gemini-4-hydrogen")
    monkeypatch.setattr(config, "LLM_STRONG_FALLBACK_MODEL", "gemini-3.8-flash")
    monkeypatch.setattr(config, "LLM_EXTRA_FALLBACK_MODELS", "gemini-3.6-flash,gemini-3.5-flash-lite")
    monkeypatch.setattr(config, "LLM_STRONG_THINKING_LEVEL", "xhigh")

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        lvl = json["generationConfig"]["thinkingConfig"]["thinkingLevel"]
        calls.append((url, lvl))
        if "gemini-4-hydrogen" in url:
            return _FakeResp(503, text_data='{"error": {"code": 503, "status": "UNAVAILABLE"}}')
        if "gemini-3.8-flash" in url:
            raise asyncio.TimeoutError("3.8 flash timeout")
        return _FakeResp(200, json_data={"candidates": [{"content": {"parts": [{"text": "OK_36"}]}}]})

    fake_session = MagicMock()
    fake_session.post = fake_post

    req = LLMRequest(task_type="strong", prompt="Hello")
    with patch("services.llm.get_session", AsyncMock(return_value=fake_session)), \
         patch("services.llm._call_llama", AsyncMock(side_effect=aiohttp.ClientConnectorError(MagicMock(), OSError("down")))):
        resp = asyncio.run(llm.route_with_retry(req, max_attempts=1))

    assert len(calls) == 4
    assert ("gemini-4-hydrogen" in calls[0][0] and calls[0][1] == "XHIGH")
    assert ("gemini-4-hydrogen" in calls[1][0] and calls[1][1] == "HIGH")
    assert ("gemini-3.8-flash" in calls[2][0] and calls[2][1] == "HIGH")
    assert ("gemini-3.6-flash" in calls[3][0] and calls[3][1] == "HIGH")
    assert "gemini-3.6-flash" in resp.model_used
    llm.clear_model_cooldowns()


def test_gemini_timeout_falls_back_to_38_flash(monkeypatch):
    llm.clear_model_cooldowns()
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(config, "LLM_STRONG_MODEL", "gemini-4-hydrogen")
    monkeypatch.setattr(config, "LLM_STRONG_FALLBACK_MODEL", "gemini-3.8-flash")
    monkeypatch.setattr(config, "LLM_EXTRA_FALLBACK_MODELS", "")

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(url)
        if "gemini-4-hydrogen" in url:
            raise asyncio.TimeoutError("sock_read timeout")
        return _FakeResp(200, json_data={"candidates": [{"content": {"parts": [{"text": "OK"}]}}]})

    fake_session = MagicMock()
    fake_session.post = fake_post

    req = LLMRequest(task_type="strong", prompt="Hello", timeout_seconds=10.0)
    with patch("services.llm.get_session", AsyncMock(return_value=fake_session)), \
         patch("services.llm._call_llama", AsyncMock(side_effect=aiohttp.ClientConnectorError(MagicMock(), OSError("down")))):
        resp = asyncio.run(llm.route_with_retry(req, max_attempts=1))

    assert len(calls) == 2
    assert "gemini-3.8-flash" in resp.model_used
    llm.clear_model_cooldowns()


def test_gemini_auth_error_fails_fast_without_retry(monkeypatch):
    llm.clear_model_cooldowns()
    monkeypatch.setattr(config, "GEMINI_API_KEY", "bad-key")
    monkeypatch.setattr(config, "LLM_STRONG_MODEL", "gemini-4-hydrogen")
    monkeypatch.setattr(config, "LLM_STRONG_FALLBACK_MODEL", "gemini-3.8-flash")
    monkeypatch.setattr(config, "LLM_EXTRA_FALLBACK_MODELS", "gemini-3.6-flash")

    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append(url)
        return _FakeResp(403, text_data='{"error": {"message": "API key expired"}}')

    fake_session = MagicMock()
    fake_session.post = fake_post

    req = LLMRequest(task_type="strong", prompt="Hello")
    with patch("services.llm.get_session", AsyncMock(return_value=fake_session)), \
         patch("services.llm._call_llama", AsyncMock(side_effect=aiohttp.ClientConnectorError(MagicMock(), OSError("down")))):
        with pytest.raises(llm.GeminiAPIError, match="API key expired"):
            asyncio.run(llm.route_with_retry(req, max_attempts=3))

    assert len(calls) == 1
    llm.clear_model_cooldowns()
