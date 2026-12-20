import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import pytest
from googleapiclient.errors import HttpError

import config
from cogs.social_publishing import (
    EditCaptionModal,
    SocialReviewButton,
    _get_edition_lock,
    build_review_embed,
    build_review_view,
    social_editions_store,
)
from models.social import PlatformPublishState, WeeklyVideoEdition
from pipeline.video.caption import build_youtube_vote_comment
from services import youtube


def test_parse_youtube_caption_and_vote_comment():
    title, desc = youtube.parse_youtube_caption(
        "Title: Top 5 Neuromorphic Papers #Shorts\n\nLine 1\nLine 2",
        fallback_title="Fallback",
    )
    assert title == "Top 5 Neuromorphic Papers #Shorts"
    assert desc == "Line 1\nLine 2"

    fb_title, fb_desc = youtube.parse_youtube_caption("Just description text", fallback_title="Fallback #Shorts")
    assert fb_title == "Fallback #Shorts"
    assert fb_desc == "Just description text"

    long_title, long_desc = youtube.parse_youtube_caption(
        f"Title: {'A' * 150}\n\n{'B' * 5500}", fallback_title="FB"
    )
    assert len(long_title) == youtube.YOUTUBE_TITLE_LIMIT
    assert len(long_desc) == youtube.YOUTUBE_DESCRIPTION_LIMIT

    comment = build_youtube_vote_comment(
        {"channel_name": "research-feed", "discussion_channel_name": "research", "discussion_duration_hours": 168},
        discord_url="https://discord.gg/Xr5jzTQSpC",
    )
    assert "https://discord.gg/Xr5jzTQSpC" in comment
    assert "#research-feed" in comment
    assert "#research" in comment
    assert "7-day" in comment


def test_is_youtube_configured_and_publish_resumable_upload_with_retry(tmp_path, monkeypatch):
    tok_path = tmp_path / "token_youtube.json"
    monkeypatch.setattr(config, "YOUTUBE_TOKEN_FILE", str(tok_path))
    monkeypatch.setattr(config, "YOUTUBE_PRIVACY_STATUS", "public")
    monkeypatch.setattr(config, "YOUTUBE_CATEGORY_ID", "28")

    assert youtube.is_youtube_configured() is False
    tok_path.write_text("{}", encoding="utf-8")
    assert youtube.is_youtube_configured() is True

    mp4 = tmp_path / "short.mp4"
    mp4.write_bytes(b"FAKE_MP4_DATA")

    err_503 = HttpError(MagicMock(status=503, reason="Service Unavailable"), b"busy")
    mock_req = MagicMock()
    mock_req.next_chunk.side_effect = [err_503, (None, {"id": "ytAbc12345"})]

    mock_videos = MagicMock()
    mock_videos.insert.return_value = mock_req
    mock_service = MagicMock()
    mock_service.videos.return_value = mock_videos
    mock_creds = MagicMock(valid=True)

    with patch("services.youtube.google_api_utils.get_credentials", return_value=mock_creds), \
         patch("services.youtube.build", return_value=mock_service), \
         patch("services.youtube.time.sleep"):
        vid, url = asyncio.run(
            youtube.publish_youtube_short(mp4, title="Top 5 #Shorts", description="Desc")
        )

    assert vid == "ytAbc12345"
    assert url == "https://youtube.com/shorts/ytAbc12345"
    insert_kwargs = mock_videos.insert.call_args.kwargs
    assert insert_kwargs["body"]["status"]["privacyStatus"] == "public"
    assert insert_kwargs["body"]["status"]["selfDeclaredMadeForKids"] is False
    assert insert_kwargs["body"]["snippet"]["categoryId"] == "28"

    with pytest.raises(ValueError, match="Invalid YouTube privacy_status"):
        asyncio.run(youtube.publish_youtube_short(mp4, title="T", description="D", privacy_status="friends"))


def test_apply_youtube_short_thumbnail_waits_for_processing_and_handles_http_error(tmp_path, monkeypatch):
    tok_path = tmp_path / "token_youtube.json"
    tok_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "YOUTUBE_TOKEN_FILE", str(tok_path))

    thumb = tmp_path / "00_intro.png"
    thumb.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")

    poll_req = MagicMock()
    poll_req.execute.side_effect = [
        {"items": [{"processingDetails": {"processingStatus": "processing"}, "status": {"uploadStatus": "uploaded"}}]},
        {"items": [{"processingDetails": {"processingStatus": "succeeded"}, "status": {"uploadStatus": "processed"}}]},
    ]
    mock_videos = MagicMock()
    mock_videos.list.return_value = poll_req
    mock_thumbs = MagicMock()
    mock_thumbs.set.return_value = MagicMock(execute=MagicMock(return_value={"items": [{}]}))

    mock_service = MagicMock()
    mock_service.videos.return_value = mock_videos
    mock_service.thumbnails.return_value = mock_thumbs

    with patch("services.youtube._load_youtube_service", return_value=mock_service), \
         patch("services.youtube.time.sleep"):
        ok, msg = asyncio.run(
            youtube.apply_youtube_short_thumbnail("yt123", thumb, wait_timeout_seconds=30, poll_interval_seconds=0.1)
        )

    assert ok is True
    assert "00_intro.png" in msg
    assert poll_req.execute.call_count == 2
    assert mock_thumbs.set.call_args.kwargs["videoId"] == "yt123"

    poll_req_ok = MagicMock(execute=MagicMock(return_value={"items": [{"processingDetails": {"processingStatus": "succeeded"}}]}))
    mock_videos.list.return_value = poll_req_ok
    mock_thumbs.set.return_value = MagicMock(
        execute=MagicMock(side_effect=HttpError(MagicMock(status=403, reason="Forbidden"), b"forbidden"))
    )
    with patch("services.youtube._load_youtube_service", return_value=mock_service):
        ok_err, msg_err = asyncio.run(youtube.apply_youtube_short_thumbnail("yt123", thumb))
    assert ok_err is False
    assert "403" in msg_err


def test_post_youtube_comment_handles_scope_success_and_http_error():
    creds_no_scope = MagicMock(valid=True)
    creds_no_scope.has_scopes.return_value = False
    with patch("services.youtube._load_youtube_creds", return_value=creds_no_scope):
        ok_missing, msg_missing = asyncio.run(youtube.post_youtube_comment("yt123", "Vote on Discord!"))
    assert ok_missing is False
    assert "youtube.force-ssl" in msg_missing

    creds_ok = MagicMock(valid=True)
    creds_ok.has_scopes.return_value = True
    mock_threads = MagicMock()
    mock_threads.insert.return_value = MagicMock(execute=MagicMock(return_value={"id": "c_abc"}))
    mock_service = MagicMock()
    mock_service.commentThreads.return_value = mock_threads

    with patch("services.youtube._load_youtube_creds", return_value=creds_ok), \
         patch("services.youtube._build_youtube_client", return_value=mock_service):
        ok, msg = asyncio.run(youtube.post_youtube_comment("yt123", "Vote on Discord!"))
    assert ok is True
    assert "Discord voting comment" in msg
    body = mock_threads.insert.call_args.kwargs["body"]
    assert body["snippet"]["videoId"] == "yt123"
    assert body["snippet"]["topLevelComment"]["snippet"]["textOriginal"] == "Vote on Discord!"

    mock_threads.insert.return_value = MagicMock(
        execute=MagicMock(side_effect=HttpError(MagicMock(status=403, reason="Forbidden"), b"disabled"))
    )
    with patch("services.youtube._load_youtube_creds", return_value=creds_ok), \
         patch("services.youtube._build_youtube_client", return_value=mock_service):
        ok_err, msg_err = asyncio.run(youtube.post_youtube_comment("yt123", "Vote on Discord!"))
    assert ok_err is False
    assert "403" in msg_err


def test_discord_hitl_youtube_approve_publishes_publicly_applies_thumbnail_and_posts_comment(tmp_path, monkeypatch):
    tok_path = tmp_path / "token_youtube.json"
    tok_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "YOUTUBE_TOKEN_FILE", str(tok_path))
    monkeypatch.setattr(config, "YOUTUBE_PRIVACY_STATUS", "unlisted")

    stills_dir = tmp_path / "stills_youtube"
    stills_dir.mkdir()
    intro_png = stills_dir / "00_intro.png"
    intro_png.write_bytes(b"PNGDATA")

    mp4 = tmp_path / "2026-12-15_youtube.mp4"
    mp4.write_bytes(b"MP4")
    edition = WeeklyVideoEdition(
        edition_id="2026-12-15",
        created_at="2026-12-15T21:05:00+00:00",
        overall_status="pending_approval",
        top5_export_path=str(tmp_path / "missing.json"),
        featured_arxiv_ids=["2612.00010"],
        platforms={
            "youtube": PlatformPublishState(
                status="pending_approval",
                rendered_mp4_path=str(mp4),
                stills_dir=str(stills_dir),
                caption_text="Title: Top 5 Neuromorphic Papers #Shorts\n\nBody copy",
                review_starter_message_id=501,
            )
        },
    )
    social_editions_store.put("2026-12-15", edition)

    embed = build_review_embed(edition, "youtube")
    assert "YouTube API (unlisted)" in embed.description

    starter_msg = MagicMock(edit=AsyncMock())
    parent_chan = MagicMock(spec=discord.TextChannel)
    parent_chan.fetch_message = AsyncMock(return_value=starter_msg)

    def _make_inter():
        inter = MagicMock()
        member = MagicMock(spec=discord.Member)
        member.guild_permissions.administrator = True
        member.roles = []
        member.mention = "<@1>"
        inter.user = member
        inter.guild = MagicMock(spec=discord.Guild)
        inter.message = MagicMock(edit=AsyncMock())
        inter.response.defer = AsyncMock()
        inter.response.send_message = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    async def _run():
        view = build_review_view("2026-12-15", "youtube")
        assert view.children[0].label == "✅ Approve & Publish"

        btn = SocialReviewButton("approve", "2026-12-15", "youtube", "✅ Approve & Publish", discord.ButtonStyle.success)
        i1 = _make_inter()
        with patch(
            "cogs.social_publishing.publish_youtube_short",
            AsyncMock(return_value=("yt999", "https://youtube.com/shorts/yt999")),
        ) as mock_pub, \
             patch(
                 "cogs.social_publishing.apply_youtube_short_thumbnail",
                 AsyncMock(return_value=(True, "Custom thumbnail set (`00_intro.png`).")),
             ) as mock_thumb, \
             patch(
                 "cogs.social_publishing.post_youtube_comment",
                 AsyncMock(return_value=(True, "Posted Discord voting comment on Short.")),
             ) as mock_comment, \
             patch("cogs.social_publishing.resolve_text_channel", return_value=parent_chan):
            await btn.callback(i1)
            assert mock_pub.await_count == 1
            mock_thumb.assert_awaited_once_with("yt999", intro_png)
            mock_comment.assert_awaited_once()
            assert mock_comment.await_args.args[0] == "yt999"
            assert config.DISCORD_INVITE_URL in mock_comment.await_args.args[1]

            i1.response.defer.assert_awaited_once_with()
            followup_text = i1.followup.send.await_args.args[0]
            assert i1.followup.send.await_args.kwargs["ephemeral"] is False
            assert "<@1>" in followup_text
            assert "00_intro.png" in followup_text
            assert "Discord voting comment" in followup_text

            i2 = _make_inter()
            await btn.callback(i2)
            assert mock_pub.await_count == 1
            assert i2.followup.send.await_args.kwargs["ephemeral"] is True
            assert "already published" in i2.followup.send.await_args.args[0].lower()

    asyncio.run(_run())

    saved = social_editions_store.get("2026-12-15")
    assert saved.overall_status == "published"
    assert saved.platforms["youtube"].external_asset_urn == "yt999"
    assert saved.platforms["youtube"].external_post_url == "https://youtube.com/shorts/yt999"
    assert "https://youtube.com/shorts/yt999" in starter_msg.edit.await_args.kwargs["content"]


def test_edit_caption_modal_defers_before_message_edit_and_releases_lock_on_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    edition = WeeklyVideoEdition(
        edition_id="2026-12-15",
        created_at="2026-12-15T21:05:00+00:00",
        overall_status="pending_approval",
        top5_export_path=str(tmp_path / "missing.json"),
        featured_arxiv_ids=["2612.00010"],
        platforms={"youtube": PlatformPublishState(status="pending_approval", caption_text="Old")},
    )
    social_editions_store.put("2026-12-15", edition)

    call_order = []

    async def fake_defer(**kwargs):
        call_order.append("defer")

    async def slow_edit(**kwargs):
        call_order.append("edit")
        raise asyncio.TimeoutError("simulated slow Discord edit")

    async def fake_followup(*args, **kwargs):
        call_order.append("followup")

    async def _run():
        src_msg = MagicMock()
        src_msg.edit = AsyncMock(side_effect=slow_edit)

        inter = MagicMock()
        inter.user = MagicMock(mention="<@1>")
        inter.response.defer = AsyncMock(side_effect=fake_defer)
        inter.response.send_message = AsyncMock()
        inter.followup.send = AsyncMock(side_effect=fake_followup)

        modal = EditCaptionModal("2026-12-15", "youtube", "Old", src_msg)
        modal.caption_input._value = "Title: Updated Short #Shorts\n\nNew desc"
        await modal.on_submit(inter)

        assert call_order == ["defer", "edit", "followup"]
        inter.response.send_message.assert_not_awaited()
        assert not _get_edition_lock("2026-12-15", "youtube").locked()

    asyncio.run(_run())
    assert social_editions_store.get("2026-12-15").platforms["youtube"].caption_text == "Title: Updated Short #Shorts\n\nNew desc"


def test_youtube_http_client_disables_308_redirects_for_resumable_uploads():
    captured_http = []

    def fake_build(name, version, http=None, cache_discovery=False):
        captured_http.append(http)
        return MagicMock()

    with patch("services.youtube.build", side_effect=fake_build):
        youtube._build_youtube_client(MagicMock(valid=True))

    assert len(captured_http) == 1
    assert 308 not in captured_http[0].http.redirect_codes
