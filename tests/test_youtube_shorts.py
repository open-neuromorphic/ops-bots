import asyncio
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo
import discord
import pytest

import config
from cogs.social_publishing import (
    EditCaptionModal,
    MarkPostedModal,
    SocialPublishingCog,
    SocialReviewButton,
    social_editions_store,
)
from models.onr import WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from models.social import PlatformPublishState, VideoRenderResult, compute_overall_status
from pipeline.onr.weekly_digest import ensure_tuesday_video_edition
from pipeline.video import renderer
from pipeline.video.caption import (
    YOUTUBE_MAX_CHARS,
    YOUTUBE_TITLE_MAX_CHARS,
    build_caption_for_platform,
    build_youtube_post,
)
from pipeline.video.formats import FORMATS, get_format
from pipeline.video.slides_common import load_theme, short_abstract


def _make_item(
    arxiv_id: str,
    rank: int,
    flames: int,
    msgs: int = 0,
    license_uri: str = "http://creativecommons.org/licenses/by/4.0/",
    license_display: str = "CC BY",
    onr_tier: str = "Gold",
    authors: list[str] | None = None,
    abstract: str | None = None,
) -> WeeklyTopPaperItem:
    auth_list = authors or ["Alice Smith", "Bob Jones"]
    return WeeklyTopPaperItem(
        rank=rank,
        arxiv_id=arxiv_id,
        title=f"Spiking Architecture {arxiv_id}",
        authors=auth_list,
        authors_display=", ".join(auth_list),
        abstract=abstract or "We evaluate an event-driven neuromorphic pipeline for low-latency robotics.",
        url=f"https://arxiv.org/abs/{arxiv_id}",
        published_date="2026-12-03T00:00:00Z",
        license=license_uri,
        license_display=license_display,
        onr_tier=onr_tier,
        poster="auto",
        proposed_at="2026-12-04T21:00:00+00:00",
        status="active",
        message_id=100 + rank,
        flame_count=flames,
        thread_messages=msgs,
        participant_count=1 if msgs else 0,
        engagement_display=f"🔥 {flames} Votes | 💬 {msgs} Comments",
    )


def _sample_export(items: list[WeeklyTopPaperItem] | None = None) -> WeeklyTopPapersExport:
    if items is None:
        items = [
            _make_item("2612.00010", 1, flames=5, msgs=2),
            _make_item("2612.00011", 2, flames=3, msgs=0),
        ]
    return WeeklyTopPapersExport(
        note="Test export",
        generated_at="2026-12-15T21:05:00+00:00",
        window=WeeklyWindow(
            days=7,
            min_age_days=7,
            start_utc="2026-12-01T21:30:00+00:00",
            end_utc="2026-12-08T21:30:00+00:00",
        ),
        guild_id=999,
        channel_id=111,
        channel_name="research-feed",
        discussion_channel_name="research",
        discussion_duration_hours=168,
        total_candidates_in_window=len(items),
        limit=5,
        items=items,
    )


def _make_admin_interaction() -> MagicMock:
    inter = MagicMock()
    member = MagicMock(spec=discord.Member)
    member.guild_permissions.administrator = True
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


def test_youtube_format_dimensions_safe_zones_and_slides():
    assert "youtube" in FORMATS
    tpl = get_format("youtube")
    assert (tpl.WIDTH, tpl.HEIGHT) == (1080, 1920)
    assert tpl.SAFE_TOP >= 120
    assert tpl.SAFE_BOTTOM >= 240
    assert tpl.SAFE_LEFT == tpl.SAFE_RIGHT
    assert tpl.SAFE_RIGHT + tpl.RIGHT_RAIL_PAD >= 130
    assert tpl.CTA_SIDE_MARGIN >= 96
    assert renderer.compute_total_duration([6.5] + [8.0] * 5 + [6.5], xfade_s=0.50) == pytest.approx(50.0)

    multi_sentence = (
        "Neuromorphic computing algorithms exploit temporal sparsity to reduce energy and latency. "
        "We present a cycle-accurate streaming compiler targeting FPGA accelerators across diverse spiking workloads. "
        "Benchmarks demonstrate up to 4.2x throughput gains with minimal LUT overhead."
    )
    assert "streaming compiler" in short_abstract(multi_sentence, 400)

    theme = load_theme()
    many_authors = ["Author One", "Author Two", "Author Three", "Author Four", "Author Five", "Author Six"]
    payload = {
        "channel_name": "research-feed",
        "discussion_channel_name": "research",
        "discussion_duration_hours": 168,
        "window": {"start_utc": "2026-12-01T21:30:00+00:00", "end_utc": "2026-12-08T21:30:00+00:00"},
        "limit": 5,
        "items": [
            _make_item("2612.00010", 1, flames=5, msgs=2, authors=many_authors, abstract=multi_sentence).model_dump(),
            _make_item(
                "2612.00099", 2, flames=4, msgs=0,
                license_uri="http://creativecommons.org/licenses/by-nc-nd/4.0/",
                license_display="CC BY-NC-ND", onr_tier="Silver",
            ).model_dump(),
            _make_item("2612.00012", 3, flames=4, msgs=1).model_dump(),
            _make_item("2612.00013", 4, flames=3, msgs=0).model_dump(),
            _make_item("2612.00014", 5, flames=2, msgs=0).model_dump(),
            _make_item("2612.00015", 6, flames=1, msgs=0).model_dump(),
        ],
    }

    slides = tpl.build_slides(payload, theme, discord_url="https://discord.gg/Xr5jzTQSpC")
    assert [name for name, _, _ in slides] == [
        "00_intro", "01_paper", "02_paper", "03_paper", "04_paper", "05_paper", "99_cta"
    ]
    assert "width:1080px;height:1920px" in slides[0][1]
    assert "font-size:82px" in slides[0][1]
    assert f"top:{tpl.SAFE_TOP}px;left:{tpl.SAFE_LEFT}px;right:{tpl.SAFE_RIGHT}px" in slides[0][1]
    assert f"padding:12px {tpl.RIGHT_RAIL_PAD}px 12px 20px" in slides[0][1]
    assert "Weekly Top 5" in slides[0][1]
    assert "2612.00099" not in slides[0][1]
    for author in many_authors:
        assert author in slides[0][1]
        assert author in slides[1][1]
    assert "cycle-accurate streaming compiler" in slides[1][1]
    assert "abstract-card" in slides[1][1]
    assert "foot-row" in slides[1][1]
    assert "Support open-source neuromorphic research" in slides[1][1]
    assert "Join our Discord community" in slides[2][1]
    assert "open-science" in slides[3][1]
    assert "Help pick next week" in slides[4][1]
    assert "Like, Subscribe &amp; join us on Discord" in slides[5][1]
    assert "#2<small>/ 5</small>" in slides[2][1]
    assert f"left:{tpl.CTA_SIDE_MARGIN}px;right:{tpl.CTA_SIDE_MARGIN}px" in slides[6][1]
    assert "Link in description" in slides[6][1]
    assert "Like &amp; Subscribe to support" in slides[6][1]

    empty_slides = tpl.build_slides({**payload, "items": []}, theme, discord_url="https://discord.gg/Xr5jzTQSpC")
    assert [name for name, _, _ in empty_slides] == ["00_intro", "99_cta"]
    assert "Be the first to vote" in empty_slides[0][1]


def test_youtube_caption_title_limit_hashtags_and_dispatcher():
    base = _sample_export()
    nc_item = _make_item(
        "2612.00099", 2, flames=9,
        license_uri="http://creativecommons.org/licenses/by-nc/4.0/",
        license_display="CC BY-NC", onr_tier="Silver",
    )
    second_open = base.items[1].model_copy(update={"rank": 3})
    export = base.model_copy(update={"items": [base.items[0], nc_item, second_open]})

    post = build_youtube_post(export)
    first_line = post.splitlines()[0]
    assert first_line.startswith("Title: ")
    title_text = first_line[len("Title: "):]
    assert len(title_text) <= YOUTUBE_TITLE_MAX_CHARS
    assert "#Shorts" in title_text
    assert "Dec 1 – 8, 2026" in title_text
    assert "2612.00010" in post
    assert "2612.00011" in post
    assert "2612.00099" not in post
    assert "#NeuromorphicComputing" in post
    assert "Osynthw" in post
    assert len(post) <= YOUTUBE_MAX_CHARS

    assert build_caption_for_platform("youtube", export) == post
    assert "Title: " not in build_caption_for_platform("linkedin", export)
    with pytest.raises(ValueError, match="Unsupported social caption platform"):
        build_caption_for_platform("tiktok", export)

    long_authors = [f"VeryLongAuthorName{i} Surname{i}" for i in range(14)]
    dense_items = [
        _make_item(f"2612.0002{idx}", idx, flames=idx, authors=long_authors).model_copy(
            update={"title": "A" * 240}
        )
        for idx in range(1, 6)
    ]
    dense_post = build_youtube_post(base.model_copy(update={"items": dense_items}))
    assert len(dense_post) <= YOUTUBE_MAX_CHARS
    assert "https://pixabay.com/music/" in dense_post

    empty_post = build_youtube_post(_sample_export(items=[]))
    assert "Top 5" in empty_post and "#Shorts" in empty_post


def test_render_slides_async_uses_youtube_9x16_viewport(tmp_path):
    export_dict = _sample_export().model_dump()
    stills_dir = tmp_path / "yt_stills"
    seen_viewports = []

    mock_page = MagicMock()
    mock_page.goto = AsyncMock()
    mock_page.evaluate = AsyncMock()
    mock_page.screenshot = AsyncMock(side_effect=lambda path, type="png", full_page=False: Path(path).write_bytes(b"PNG"))

    async def fake_new_context(**kwargs):
        seen_viewports.append(kwargs.get("viewport"))
        return MagicMock(new_page=AsyncMock(return_value=mock_page), close=AsyncMock())

    mock_browser = MagicMock(new_context=AsyncMock(side_effect=fake_new_context), close=AsyncMock())
    mock_pw = MagicMock()
    mock_pw.chromium.launch = AsyncMock(return_value=mock_browser)

    class _FakeAsyncPW:
        async def __aenter__(self):
            return mock_pw
        async def __aexit__(self, exc_type, exc, tb):
            return False

    with patch("pipeline.video.renderer.async_playwright", return_value=_FakeAsyncPW()), \
         patch("pipeline.video.renderer.find_chromium_executable", return_value="/usr/bin/google-chrome"):
        rendered = asyncio.run(renderer.render_slides_async(export_dict, stills_dir, target="youtube"))

    assert seen_viewports == [{"width": 1080, "height": 1920}]
    assert [p.name for p, _ in rendered] == ["00_intro.png", "01_paper.png", "02_paper.png", "99_cta.png"]
    assert [dur for _, dur in rendered] == [6.5, 8.0, 8.0, 6.5]


def test_multiplatform_tuesday_queue_renders_separate_threads_and_tracks_partial_publish(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "SOCIAL_VIDEOS_DIR", str(tmp_path / "artifacts" / "social_videos"))
    monkeypatch.setattr(config, "DISCORD_GUILD_ID", 999)
    monkeypatch.setattr(config, "SOCIAL_VIDEO_PLATFORMS", ["linkedin", "youtube"])
    monkeypatch.setattr(config, "LINKEDIN_ACCESS_TOKEN", None)
    monkeypatch.setattr(config, "YOUTUBE_TOKEN_FILE", str(tmp_path / "missing_yt_token.json"))

    export = _sample_export()
    mock_guild = MagicMock(spec=discord.Guild)
    tue_pt = datetime(2026, 12, 15, 13, 5, tzinfo=ZoneInfo("America/Los_Angeles"))

    with patch("pipeline.onr.weekly_digest.build_weekly_top_papers_export", AsyncMock(return_value=export)):
        edition = asyncio.run(ensure_tuesday_video_edition(mock_guild, now=tue_pt))

    assert edition is not None
    assert set(edition.platforms.keys()) == {"linkedin", "youtube"}
    assert edition.platforms["youtube"].status == "pending_render"

    render_targets = []

    async def fake_render(data, out_mp4, stills_dir=None, target="linkedin", **kw):
        render_targets.append(target)
        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        out_mp4.write_bytes(b"MP4DATA")
        return VideoRenderResult(
            out_mp4=out_mp4, stills_dir=stills_dir, duration_seconds=14.8,
            slide_names=["00_intro.png", "01_paper.png", "99_cta.png"], file_size_bytes=7,
        )

    thread_ids = iter([77001, 77002])
    starter_ids = iter([66001, 66002])
    created_threads = {}

    async def fake_chan_send(**kwargs):
        sid = next(starter_ids)
        tid = next(thread_ids)
        th = MagicMock(id=tid)
        th.send = AsyncMock(return_value=MagicMock(id=tid + 100, channel=th))
        created_threads[tid] = th
        st = MagicMock(id=sid)
        st.create_thread = AsyncMock(return_value=th)
        return st

    review_chan = MagicMock(spec=discord.TextChannel, id=555)
    review_chan.name = "social-media-coordination"
    review_chan.guild = MagicMock(filesize_limit=20 * 1024 * 1024)
    review_chan.send = AsyncMock(side_effect=fake_chan_send)

    bot = MagicMock()
    bot.get_guild.return_value = MagicMock(spec=discord.Guild)
    cog = SocialPublishingCog(bot)

    with patch("cogs.social_publishing.resolve_text_channel", return_value=review_chan), \
         patch("cogs.social_publishing.render_video_edition_async", side_effect=fake_render):
        processed = asyncio.run(cog.process_pending_editions())

    assert processed == 2
    assert render_targets == ["linkedin", "youtube"]
    saved = social_editions_store.get("2026-12-15")
    assert saved.overall_status == "pending_approval"
    assert saved.platforms["youtube"].review_thread_id == 77002
    assert "#Shorts" in (saved.platforms["youtube"].caption_text or "")
    assert "Title: " in (saved.platforms["youtube"].caption_text or "")
    assert "Title: " not in (saved.platforms["linkedin"].caption_text or "")

    async def _check_modal_and_mark_posted():
        yt_modal = EditCaptionModal("2026-12-15", "youtube", "Caption", MagicMock(edit=AsyncMock()))
        assert yt_modal.caption_input.max_length == YOUTUBE_MAX_CHARS

        yt_btn = SocialReviewButton("approve", "2026-12-15", "youtube", "✅ Mark Posted", discord.ButtonStyle.success)
        inter_btn = _make_admin_interaction()
        await yt_btn.callback(inter_btn)
        assert isinstance(inter_btn.response.send_modal.await_args.args[0], MarkPostedModal)

        modal = MarkPostedModal("2026-12-15", "youtube", inter_btn.message)
        modal.post_url_input._value = "https://youtube.com/shorts/abc123"
        with patch("cogs.social_publishing.resolve_text_channel", return_value=review_chan):
            await modal.on_submit(_make_admin_interaction())

    asyncio.run(_check_modal_and_mark_posted())

    after_yt = social_editions_store.get("2026-12-15")
    assert after_yt.platforms["youtube"].status == "published"
    assert after_yt.platforms["youtube"].external_post_url == "https://youtube.com/shorts/abc123"
    assert after_yt.overall_status == "pending_approval"

    assert compute_overall_status({
        "linkedin": PlatformPublishState(status="rejected"),
        "youtube": PlatformPublishState(status="published"),
    }) == "published"
    assert compute_overall_status({
        "linkedin": PlatformPublishState(status="published"),
        "youtube": PlatformPublishState(status="published"),
    }) == "published"
