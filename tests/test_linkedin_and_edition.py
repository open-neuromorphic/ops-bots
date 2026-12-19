import asyncio
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo
import discord
import pytest

import config
from models.onr import WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from models.social import WeeklyVideoEdition
from pipeline.onr.weekly_digest import ensure_tuesday_video_edition, social_editions_store
from services import linkedin


class _FakeResp:
    def __init__(self, status: int, json_data=None, text_data: str = "", headers=None):
        self.status = status
        self._json = json_data if json_data is not None else {}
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


def test_publish_linkedin_video_chunked_upload_poll_and_post(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LINKEDIN_ACCESS_TOKEN", "tok-123")
    monkeypatch.setattr(config, "LINKEDIN_AUTHOR_URN", "urn:li:organization:42")
    monkeypatch.setattr(config, "LINKEDIN_API_VERSION", "202611")
    assert linkedin.is_linkedin_configured() is True

    mp4 = tmp_path / "weekly.mp4"
    mp4.write_bytes(b"0123456789")

    post_calls, put_calls, get_calls = [], [], []
    poll_responses = [
        _FakeResp(200, json_data={"status": "PROCESSING"}),
        _FakeResp(200, json_data={"status": "AVAILABLE"}),
    ]

    def fake_post(url, json=None, headers=None):
        post_calls.append((url, json, headers))
        if "action=initializeUpload" in url:
            return _FakeResp(
                200,
                json_data={
                    "value": {
                        "video": "urn:li:video:abc",
                        "uploadToken": "utok",
                        "uploadInstructions": [
                            {"uploadUrl": "https://dms.linkedin.com/part1", "firstByte": 0, "lastByte": 4},
                            {"uploadUrl": "https://dms.linkedin.com/part2", "firstByte": 5, "lastByte": 9},
                        ],
                    }
                },
            )
        if "action=finalizeUpload" in url:
            return _FakeResp(200, json_data={})
        if url.endswith("/rest/posts"):
            return _FakeResp(201, json_data={}, headers={"x-restli-id": "urn:li:share:999"})
        raise AssertionError(f"Unexpected POST {url}")

    def fake_put(url, data=None, headers=None):
        put_calls.append((url, data, headers))
        etag = '"etag1"' if url.endswith("part1") else '"etag2"'
        return _FakeResp(200, headers={"ETag": etag})

    def fake_get(url, headers=None):
        get_calls.append((url, headers))
        return poll_responses.pop(0)

    fake_session = MagicMock(post=fake_post, put=fake_put, get=fake_get)
    with patch("services.linkedin.get_session", AsyncMock(return_value=fake_session)), \
         patch("services.linkedin.asyncio.sleep", AsyncMock()):
        video_urn, post_urn, post_url = asyncio.run(
            linkedin.publish_linkedin_video(mp4, commentary="Top 5 papers!", title="ONM Weekly Top 5")
        )

    assert video_urn == "urn:li:video:abc"
    assert post_urn == "urn:li:share:999"
    assert post_url == "https://www.linkedin.com/feed/update/urn:li:share:999/"
    assert [(u, d) for u, d, _ in put_calls] == [
        ("https://dms.linkedin.com/part1", b"01234"),
        ("https://dms.linkedin.com/part2", b"56789"),
    ]
    assert post_calls[1][1]["finalizeUploadRequest"]["uploadedPartIds"] == ['"etag1"', '"etag2"']
    assert post_calls[2][1]["content"]["media"]["id"] == "urn:li:video:abc"
    assert post_calls[2][2]["Linkedin-Version"] == "202611"
    assert len(get_calls) == 2


def test_linkedin_processing_failed_403_grace_and_config_guard(monkeypatch):
    monkeypatch.setattr(config, "LINKEDIN_ACCESS_TOKEN", None)
    monkeypatch.setattr(config, "LINKEDIN_AUTHOR_URN", "urn:li:organization:42")
    assert linkedin.is_linkedin_configured() is False

    monkeypatch.setattr(config, "LINKEDIN_ACCESS_TOKEN", "tok-123")
    fail_session = MagicMock(get=lambda url, headers=None: _FakeResp(200, json_data={"status": "PROCESSING_FAILED"}))
    with patch("services.linkedin.get_session", AsyncMock(return_value=fail_session)):
        with pytest.raises(linkedin.LinkedInAPIError, match="PROCESSING_FAILED"):
            asyncio.run(linkedin.wait_for_video_available("urn:li:video:bad", poll_interval=0.01))

    forbidden_session = MagicMock(get=lambda url, headers=None: _FakeResp(403, text_data="forbidden"))
    with patch("services.linkedin.get_session", AsyncMock(return_value=forbidden_session)), \
         patch("services.linkedin.asyncio.sleep", AsyncMock()):
        status = asyncio.run(linkedin.wait_for_video_available("urn:li:video:ro", poll_interval=0.01))
    assert status == "UNKNOWN_UNREADABLE"


def test_ensure_tuesday_video_edition_idempotent_dedup_and_empty_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "SOCIAL_VIDEOS_DIR", str(tmp_path / "artifacts" / "social_videos"))

    social_editions_store.put(
        "2026-12-08",
        WeeklyVideoEdition(
            edition_id="2026-12-08",
            created_at="2026-12-08T21:05:00+00:00",
            overall_status="published",
            top5_export_path=str(tmp_path / "old.json"),
            featured_arxiv_ids=["2612.00099"],
        ),
    )

    sample_item = WeeklyTopPaperItem(
        rank=1, arxiv_id="2612.00010", title="Paper One", authors=["Alice"],
        authors_display="Alice", abstract="Abs", url="https://arxiv.org/abs/2612.00010",
        published_date="2026-12-03T00:00:00Z", license="http://creativecommons.org/licenses/by/4.0/",
        license_display="CC BY", onr_tier="Gold", poster="auto", proposed_at="2026-12-04T21:00:00+00:00",
        status="active", message_id=101, flame_count=4, thread_messages=1, participant_count=1,
        engagement_display="🔥 4 Votes | 💬 1 Comments",
    )
    export_obj = WeeklyTopPapersExport(
        note="ok", generated_at="2026-12-15T21:05:00+00:00",
        window=WeeklyWindow(days=7, min_age_days=7, start_utc="2026-12-01T21:30:00+00:00", end_utc="2026-12-08T21:30:00+00:00"),
        guild_id=999, channel_id=111, channel_name="research-feed",
        total_candidates_in_window=1, limit=5, items=[sample_item],
    )

    mock_guild = MagicMock(spec=discord.Guild)
    tue_pt = datetime(2026, 12, 15, 13, 5, tzinfo=ZoneInfo("America/Los_Angeles"))

    with patch("pipeline.onr.weekly_digest.build_weekly_top_papers_export", AsyncMock(return_value=export_obj)) as mock_build:
        ed = asyncio.run(ensure_tuesday_video_edition(mock_guild, now=tue_pt))
        assert ed is not None
        assert ed.edition_id == "2026-12-15"
        assert ed.overall_status == "data_ready"
        assert ed.featured_arxiv_ids == ["2612.00010"]
        assert ed.platforms["linkedin"].status == "pending_render"
        assert Path(ed.top5_export_path).is_file()
        assert mock_build.await_args.kwargs["exclude_arxiv_ids"] == {"2612.00099"}

        # Idempotent second call on the same Tuesday returns None
        assert asyncio.run(ensure_tuesday_video_edition(mock_guild, now=tue_pt)) is None
        assert mock_build.await_count == 1

    # Empty cohort marks edition skipped
    empty_export = export_obj.model_copy(update={"items": [], "total_candidates_in_window": 0})
    next_tue = datetime(2026, 12, 22, 13, 5, tzinfo=ZoneInfo("America/Los_Angeles"))
    with patch("pipeline.onr.weekly_digest.build_weekly_top_papers_export", AsyncMock(return_value=empty_export)):
        ed_empty = asyncio.run(ensure_tuesday_video_edition(mock_guild, now=next_tue))
    assert ed_empty is not None
    assert ed_empty.overall_status == "skipped"
    assert ed_empty.platforms == {}
