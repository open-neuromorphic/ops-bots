import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo
import discord

import config
from cogs.onr_research import ONRResearchCog
from cogs.social_publishing import (
    EditCaptionModal,
    MarkPostedModal,
    SocialPublishingCog,
    SocialReviewButton,
    social_editions_store,
)
from models.onr import ArxivPaper, ONRState, WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from models.social import PlatformPublishState, VideoRenderResult, WeeklyVideoEdition
from ops.preview_weekly_video import build_local_db_export, find_latest_edition_export, resolve_preview_export
from pipeline.onr.orchestrator import onr_papers_store, onr_stats_store


def _seed_edition(tmp_path: Path, edition_id: str = "2026-12-15") -> WeeklyVideoEdition:
    export = WeeklyTopPapersExport(
        note="test",
        generated_at="2026-12-15T21:05:00+00:00",
        window=WeeklyWindow(days=7, min_age_days=7, start_utc="2026-12-01T21:30:00+00:00", end_utc="2026-12-08T21:30:00+00:00"),
        guild_id=999,
        channel_id=111,
        channel_name="research-feed",
        discussion_channel_name="research",
        total_candidates_in_window=1,
        limit=5,
        items=[
            WeeklyTopPaperItem(
                rank=1, arxiv_id="2612.00010", title="Spiking Paper", authors=["Alice"],
                authors_display="Alice", abstract="Abs", url="https://arxiv.org/abs/2612.00010",
                published_date="2026-12-03T00:00:00Z", license="http://creativecommons.org/licenses/by/4.0/",
                license_display="CC BY", onr_tier="Gold", poster="auto", proposed_at="2026-12-04T21:00:00+00:00",
                status="active", message_id=101, flame_count=5, thread_messages=1, participant_count=1,
                engagement_display="🔥 5 Votes | 💬 1 Comments",
            )
        ],
    )
    export_path = tmp_path / "artifacts" / "social_videos" / edition_id / "top5_export.json"
    export_path.parent.mkdir(parents=True, exist_ok=True)
    export_path.write_text(export.model_dump_json(indent=2), encoding="utf-8")

    ed = WeeklyVideoEdition(
        edition_id=edition_id,
        created_at="2026-12-15T21:05:00+00:00",
        overall_status="data_ready",
        top5_export_path=str(export_path),
        featured_arxiv_ids=["2612.00010"],
        platforms={"linkedin": PlatformPublishState(status="pending_render")},
    )
    social_editions_store.put(edition_id, ed)
    return ed


def _make_interaction(is_admin: bool = True) -> MagicMock:
    inter = MagicMock()
    member = MagicMock(spec=discord.Member)
    member.guild_permissions.administrator = is_admin
    member.roles = []
    member.mention = "<@1>"
    inter.user = member
    inter.guild = MagicMock(spec=discord.Guild)
    inter.message = MagicMock()
    inter.message.edit = AsyncMock()
    inter.response.defer = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.send_modal = AsyncMock()
    inter.followup.send = AsyncMock()
    return inter


def test_process_pending_editions_posts_review_in_thread_without_caption_txt_or_featured_field(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "SOCIAL_VIDEOS_DIR", str(tmp_path / "artifacts" / "social_videos"))
    monkeypatch.setattr(config, "DISCORD_GUILD_ID", 999)
    monkeypatch.setattr(config, "LINKEDIN_ACCESS_TOKEN", None)
    _seed_edition(tmp_path, "2026-12-15")

    async def fake_render(data, out_mp4, stills_dir=None, target="linkedin", **kw):
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        out_mp4.write_bytes(b"MP4DATA")
        return VideoRenderResult(
            out_mp4=out_mp4, stills_dir=stills_dir, duration_seconds=14.8,
            slide_names=["00_intro.png", "01_paper.png", "99_cta.png"], file_size_bytes=7,
        )

    review_thread = MagicMock(id=77701)
    review_thread.send = AsyncMock(return_value=MagicMock(id=88801, channel=review_thread))
    starter_msg = MagicMock(id=77700)
    starter_msg.create_thread = AsyncMock(return_value=review_thread)

    review_chan = MagicMock(spec=discord.TextChannel, id=555)
    review_chan.name = "social-media-coordination"
    review_chan.guild = MagicMock(filesize_limit=20 * 1024 * 1024)
    review_chan.send = AsyncMock(return_value=starter_msg)

    bot = MagicMock()
    bot.get_guild.return_value = MagicMock(spec=discord.Guild)
    cog = SocialPublishingCog(bot)

    with patch("cogs.social_publishing.resolve_text_channel", return_value=review_chan), \
         patch("cogs.social_publishing.render_video_edition_async", side_effect=fake_render):
        processed = asyncio.run(cog.process_pending_editions())

    assert processed == 1
    saved = social_editions_store.get("2026-12-15")
    li = saved.platforms["linkedin"]
    assert saved.overall_status == "pending_approval"
    assert li.review_thread_id == 77701
    assert li.review_starter_message_id == 77700
    assert li.review_message_id == 88801

    review_chan.send.assert_awaited_once()
    starter_msg.create_thread.assert_awaited_once()
    send_kwargs = review_thread.send.await_args.kwargs
    assert len(send_kwargs["files"]) == 1
    assert send_kwargs["files"][0].filename == "2026-12-15_linkedin.mp4"
    embed = send_kwargs["embed"]
    assert len(embed.fields) == 0
    assert "Manual Posting" in embed.description
    assert "LINKEDIN_ACCESS_TOKEN" not in embed.description
    assert "Spiking Paper" in embed.description
    labels = [c.label for c in send_kwargs["view"].children]
    assert "✅ Mark Posted" in labels
    assert all(len(c.custom_id) <= 100 for c in send_kwargs["view"].children)


def test_approve_button_rbac_publishes_via_api_and_blocks_double_publish(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "SOCIAL_VIDEOS_DIR", str(tmp_path / "artifacts" / "social_videos"))
    monkeypatch.setattr(config, "LINKEDIN_ACCESS_TOKEN", "tok-123")
    monkeypatch.setattr(config, "LINKEDIN_AUTHOR_URN", "urn:li:organization:42")

    ed = _seed_edition(tmp_path, "2026-12-15")
    mp4 = tmp_path / "2026-12-15_linkedin.mp4"
    mp4.write_bytes(b"MP4")
    ed.overall_status = "pending_approval"
    ed.platforms["linkedin"] = PlatformPublishState(
        status="pending_approval", rendered_mp4_path=str(mp4), caption_text="Caption text"
    )
    social_editions_store.put("2026-12-15", ed)

    btn = SocialReviewButton("approve", "2026-12-15", "linkedin", "Approve", discord.ButtonStyle.success)

    unauth = _make_interaction(is_admin=False)
    assert asyncio.run(btn.interaction_check(unauth)) is False
    unauth.response.send_message.assert_awaited_once()

    admin_inter = _make_interaction(is_admin=True)
    with patch(
        "cogs.social_publishing.publish_linkedin_video",
        AsyncMock(return_value=("urn:li:video:v1", "urn:li:share:p1", "https://www.linkedin.com/feed/update/urn:li:share:p1/")),
    ) as mock_pub:
        assert asyncio.run(btn.interaction_check(admin_inter)) is True
        asyncio.run(btn.callback(admin_inter))

        updated = social_editions_store.get("2026-12-15")
        assert updated.overall_status == "published"
        assert updated.platforms["linkedin"].external_asset_urn == "urn:li:video:v1"
        assert mock_pub.await_count == 1

        admin_inter_2 = _make_interaction(is_admin=True)
        asyncio.run(btn.callback(admin_inter_2))
        assert mock_pub.await_count == 1
        assert "already published" in admin_inter_2.followup.send.await_args.args[0].lower()


def test_manual_mode_opens_mark_posted_modal_updates_starter_and_supports_edit_and_reject(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "SOCIAL_VIDEOS_DIR", str(tmp_path / "artifacts" / "social_videos"))
    monkeypatch.setattr(config, "LINKEDIN_ACCESS_TOKEN", None)

    ed = _seed_edition(tmp_path, "2026-12-15")
    mp4 = tmp_path / "2026-12-15_linkedin.mp4"
    mp4.write_bytes(b"MP4")
    ed.overall_status = "pending_approval"
    ed.platforms["linkedin"] = PlatformPublishState(
        status="pending_approval",
        rendered_mp4_path=str(mp4),
        caption_text="Old caption",
        review_starter_message_id=77700,
    )
    social_editions_store.put("2026-12-15", ed)

    # Clicking Approve/Mark Posted when API is unconfigured opens MarkPostedModal (no .env error)
    inter = _make_interaction(is_admin=True)
    approve_btn = SocialReviewButton("approve", "2026-12-15", "linkedin", "✅ Mark Posted", discord.ButtonStyle.success)
    asyncio.run(approve_btn.callback(inter))
    inter.response.send_modal.assert_awaited_once()
    assert isinstance(inter.response.send_modal.await_args.args[0], MarkPostedModal)

    # Edit caption modal updates embed cleanly without touching attachments
    async def _run_edit():
        modal = EditCaptionModal("2026-12-15", "linkedin", "Old caption", inter.message)
        modal.caption_input._value = "Polished LinkedIn caption"
        await modal.on_submit(_make_interaction(is_admin=True))

    asyncio.run(_run_edit())
    assert social_editions_store.get("2026-12-15").platforms["linkedin"].caption_text == "Polished LinkedIn caption"
    assert "attachments" not in inter.message.edit.await_args.kwargs

    # MarkPostedModal records optional URL, disables buttons, and updates starter message
    starter_msg = MagicMock(edit=AsyncMock())
    parent_chan = MagicMock(spec=discord.TextChannel)
    parent_chan.fetch_message = AsyncMock(return_value=starter_msg)

    async def _run_mark_posted():
        modal = MarkPostedModal("2026-12-15", "linkedin", inter.message)
        modal.post_url_input._value = "https://www.linkedin.com/feed/update/urn:li:activity:123/"
        submit_inter = _make_interaction(is_admin=True)
        with patch("cogs.social_publishing.resolve_text_channel", return_value=parent_chan):
            await modal.on_submit(submit_inter)

    asyncio.run(_run_mark_posted())
    published = social_editions_store.get("2026-12-15")
    assert published.overall_status == "published"
    assert published.platforms["linkedin"].status == "published"
    assert published.platforms["linkedin"].external_post_url == "https://www.linkedin.com/feed/update/urn:li:activity:123/"
    assert "published" in starter_msg.edit.await_args.kwargs["content"]

    # Reject on a separate pending edition marks skipped/rejected
    ed2 = _seed_edition(tmp_path, "2026-12-22")
    ed2.overall_status = "pending_approval"
    ed2.platforms["linkedin"] = PlatformPublishState(status="pending_approval", rendered_mp4_path=str(mp4), caption_text="Cap")
    social_editions_store.put("2026-12-22", ed2)
    reject_btn = SocialReviewButton("reject", "2026-12-22", "linkedin", "Reject", discord.ButtonStyle.danger)
    asyncio.run(reject_btn.callback(_make_interaction(is_admin=True)))
    assert social_editions_store.get("2026-12-22").platforms["linkedin"].status == "rejected"


def test_onr_research_tuesday_hook_runs_tuesday_and_catches_up_wednesday(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "SOCIAL_VIDEOS_DIR", str(tmp_path / "artifacts" / "social_videos"))
    monkeypatch.setattr(config, "DISCORD_GUILD_ID", 999)
    monkeypatch.setattr(config, "ONR_POLL_TIMEZONE", "America/Los_Angeles")
    la = ZoneInfo("America/Los_Angeles")

    bot = MagicMock()
    bot.get_guild.return_value = MagicMock(spec=discord.Guild)
    with patch("discord.ext.tasks.Loop.start"):
        cog = ONRResearchCog(bot)

    with patch("cogs.onr_research.ensure_tuesday_video_edition", AsyncMock()) as mock_ensure:
        asyncio.run(cog._maybe_queue_weekly_edition(now=datetime(2026, 12, 18, 13, 0, tzinfo=la)))
        mock_ensure.assert_not_awaited()
        asyncio.run(cog._maybe_queue_weekly_edition(now=datetime(2026, 12, 16, 13, 0, tzinfo=la)))
        assert mock_ensure.await_count == 1
        _seed_edition(tmp_path, "2026-12-15")
        asyncio.run(cog._maybe_queue_weekly_edition(now=datetime(2026, 12, 16, 13, 0, tzinfo=la)))
        assert mock_ensure.await_count == 1
        asyncio.run(cog._maybe_queue_weekly_edition(now=datetime(2026, 12, 15, 13, 0, tzinfo=la)))
        assert mock_ensure.await_count == 2


def test_preview_weekly_video_offline_db_latest_and_sample_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "SOCIAL_VIDEOS_DIR", str(tmp_path / "artifacts" / "social_videos"))

    # Empty DB + no editions -> gracefully falls back to built-in sample
    default_args = SimpleNamespace(sample=False, edition=None, latest=False, days=None, min_age=None, limit=5)
    exp_sample, desc = resolve_preview_export(default_args)
    assert len(exp_sample.items) == 5 and "sample" in desc

    # Seed local onr.db with 1 CC BY paper and 1 CC BY-NC paper in [T-14d, T-7d)
    now = datetime.now(timezone.utc)
    in_window = (now - timedelta(days=10)).isoformat()
    onr_papers_store.put(
        "2612.00501",
        ArxivPaper(
            arxiv_id="2612.00501", title="Permissive Paper", summary="Abs", authors=["Alice"],
            published_date=in_window, url="https://arxiv.org/abs/2612.00501",
            license="http://creativecommons.org/licenses/by/4.0/", is_open_license=True,
        ),
    )
    onr_papers_store.put(
        "2612.00502",
        ArxivPaper(
            arxiv_id="2612.00502", title="NC Paper", summary="Abs", authors=["Bob"],
            published_date=in_window, url="https://arxiv.org/abs/2612.00502",
            license="http://creativecommons.org/licenses/by-nc/4.0/", is_open_license=True,
        ),
    )
    onr_stats_store.put("2612.00501", ONRState(arxiv_id="2612.00501", status="proposed", message_id=1, proposed_at=in_window, thumbs_up=3))
    onr_stats_store.put("2612.00502", ONRState(arxiv_id="2612.00502", status="proposed", message_id=2, proposed_at=in_window, thumbs_up=9))

    db_exp = build_local_db_export(days=7, min_age_days=7, limit=5, now=now)
    assert [it.arxiv_id for it in db_exp.items] == ["2612.00501"]

    _seed_edition(tmp_path, "2026-12-15")
    latest = find_latest_edition_export()
    assert latest is not None and latest[0] == "2026-12-15"
