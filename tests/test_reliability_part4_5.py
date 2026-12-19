import asyncio
import json
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import pytest

import config
from cogs.menu_scribe import handle_ff_set_tier, handle_review_action
from context_engine.library_index import ContextLibrary
from pipeline.ingest import fireflies
from pipeline.summarize.transcript import count_stale_summaries, summarize_stale_transcripts
from utils.menu_framework import MenuSession


class _FakeResp:
    def __init__(self, status: int, json_data=None, headers=None):
        self.status = status
        self._json = json_data or {}
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def json(self):
        return self._json

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def test_fireflies_graphql_bounds_retries_and_aborts_long_daily_backoff(monkeypatch):
    monkeypatch.setattr(config, "FIREFLIES_API_KEY", "ff-key")

    far_future_ms = int((time.time() + 21600) * 1000)
    long_wait_resp = _FakeResp(
        200,
        json_data={
            "errors": [{
                "extensions": {
                    "code": "too_many_requests",
                    "metadata": {"retryAfter": far_future_ms},
                }
            }]
        },
    )
    fake_session = MagicMock(post=MagicMock(return_value=long_wait_resp))
    sleep_mock = AsyncMock()
    with patch("pipeline.ingest.fireflies.get_session", AsyncMock(return_value=fake_session)), \
         patch("pipeline.ingest.fireflies.asyncio.sleep", sleep_mock):
        with pytest.raises(fireflies.FirefliesRateLimitError, match="aborting"):
            asyncio.run(fireflies._graphql_request("query { user { name } }", max_retries=2, max_sleep_seconds=60.0))
    sleep_mock.assert_not_awaited()

    resp_429 = _FakeResp(429, headers={"Retry-After": "2"})
    fake_session_429 = MagicMock(post=MagicMock(return_value=resp_429))
    sleep_mock_2 = AsyncMock()
    with patch("pipeline.ingest.fireflies.get_session", AsyncMock(return_value=fake_session_429)), \
         patch("pipeline.ingest.fireflies.asyncio.sleep", sleep_mock_2):
        with pytest.raises(fireflies.FirefliesRateLimitError):
            asyncio.run(fireflies._graphql_request("query { user { name } }", max_retries=2, max_sleep_seconds=60.0))
    assert sleep_mock_2.await_count == 2
    assert fireflies._parse_retry_after("Sat, 19 Dec 2026 12:00:00 GMT", default=10.0) >= 1.0


def test_context_library_thread_safety_under_concurrent_reads_and_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    ContextLibrary._instance = None
    lib = ContextLibrary()
    errors = []

    def writer():
        try:
            with lib.batch():
                for i in range(40):
                    lib.add_or_update(
                        f"doc:{i}",
                        title=f"Doc {i}",
                        date="2026-12-01",
                        source_type="meeting_transcript",
                        category_tag="onr-meeting",
                    )
        except Exception as e:
            errors.append(e)

    def reader():
        try:
            for _ in range(60):
                _ = lib.query(source_type="meeting_transcript")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader), threading.Thread(target=reader)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ContextLibrary._instance = None
    assert errors == []


def test_fast_stale_count_skips_disk_hashing_and_summarizer_flushes_per_item(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SUMMARIES_DIR", str(tmp_path / "artifacts" / "summaries"))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    (tmp_path / "meta").mkdir(parents=True)
    (tmp_path / "meta" / "entity_glossary.json").write_text("{}", encoding="utf-8")

    src1 = tmp_path / "t1.txt"
    src2 = tmp_path / "t2.txt"
    src1.write_text("A" * 6000, encoding="utf-8")
    src2.write_text("B" * 6000, encoding="utf-8")

    ContextLibrary._instance = None
    lib = ContextLibrary()
    lib.add_or_update("fireflies:1", title="T1", date="2026-12-01", source_type="meeting_transcript", category_tag="onr-meeting", source_path=str(src1), content_hash="h1", audience_tier="onr_dev")
    lib.add_or_update("fireflies:2", title="T2", date="2026-12-02", source_type="meeting_transcript", category_tag="onr-meeting", source_path=str(src2), content_hash="h2", audience_tier="onr_dev")

    with patch("services.cache.hash_of", side_effect=AssertionError("fast_check must not hash disk files")):
        total, llm_needed = count_stale_summaries(lib, fast_check=True)
    assert (total, llm_needed) == (2, 2)

    call_num = 0

    async def flaky_route(req):
        nonlocal call_num
        call_num += 1
        if call_num == 1:
            return MagicMock(content='{"markdown_summary": "First ok"}', model_used="mock", input_tokens=10, output_tokens=5)
        raise RuntimeError("Transient failure on second item")

    with patch("pipeline.summarize.transcript.route_with_retry", side_effect=flaky_route):
        with pytest.raises(RuntimeError, match="Transient failure"):
            asyncio.run(summarize_stale_transcripts(lib))

    disk_lib = json.loads((tmp_path / "library.json").read_text(encoding="utf-8"))
    assert disk_lib["fireflies:2"].get("summary_path") is not None
    assert disk_lib["fireflies:1"].get("summary_path") is None
    ContextLibrary._instance = None


def test_menu_scribe_review_refuses_corrupt_ledger_and_ff_set_tier_defers(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    meta_dir = tmp_path / "meta"
    meta_dir.mkdir(parents=True)
    (meta_dir / "threads_ledger.json").write_text("{corrupt", encoding="utf-8")
    (meta_dir / "pending_review.json").write_text(
        json.dumps([{"thread_id": "t1", "status": "active", "date": "2026-12-19", "history_note": "Note", "source_run": "digest:ec:2026-12"}]),
        encoding="utf-8",
    )

    session = MenuSession(session_id="s45", bot_id="onm-scribe", owner_id=1)
    inter = MagicMock()
    inter.type = discord.InteractionType.component
    inter.response.is_done.return_value = False
    inter.response.defer = AsyncMock()
    inter.response.edit_message = AsyncMock()

    with patch("cogs.menu_scribe.update_menu_message", AsyncMock()) as mock_upd:
        asyncio.run(handle_review_action(inter, session, "accept"))

    assert (meta_dir / "threads_ledger.json").read_text(encoding="utf-8") == "{corrupt"
    assert "Review action blocked" in mock_upd.await_args.args[1].content

    session2 = MenuSession(session_id="s46", bot_id="onm-scribe", owner_id=1, data_context={})
    inter2 = MagicMock()
    inter2.response.is_done.return_value = False
    inter2.response.defer = AsyncMock()
    with patch("cogs.menu_scribe.handle_nav_ff_classify", AsyncMock()):
        asyncio.run(handle_ff_set_tier(inter2, session2, "onr_dev"))
    inter2.response.defer.assert_awaited_once()
