import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from models.onr import WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from pipeline.video import renderer
from pipeline.video.caption import (
    YOUTUBE_MAX_CHARS,
    YOUTUBE_TITLE_MAX_CHARS,
    build_caption_for_platform,
    build_youtube_post,
)
from pipeline.video.formats import FORMATS, get_format
from pipeline.video.slides_common import load_theme


def _make_item(
    arxiv_id: str,
    rank: int,
    flames: int,
    msgs: int = 0,
    license_uri: str = "http://creativecommons.org/licenses/by/4.0/",
    license_display: str = "CC BY",
    onr_tier: str = "Gold",
    authors: list[str] | None = None,
) -> WeeklyTopPaperItem:
    auth_list = authors or ["Alice Smith", "Bob Jones"]
    return WeeklyTopPaperItem(
        rank=rank,
        arxiv_id=arxiv_id,
        title=f"Spiking Architecture {arxiv_id}",
        authors=auth_list,
        authors_display=", ".join(auth_list),
        abstract="We evaluate an event-driven neuromorphic pipeline for low-latency robotics.",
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


def test_youtube_format_dimensions_safe_zones_and_slides():
    assert "youtube" in FORMATS
    tpl = get_format("youtube")
    assert (tpl.WIDTH, tpl.HEIGHT) == (1080, 1920)
    assert tpl.SAFE_TOP >= 140
    assert tpl.SAFE_BOTTOM >= 360
    assert tpl.SAFE_RIGHT >= 120

    theme = load_theme()
    many_authors = ["Author One", "Author Two", "Author Three", "Author Four", "Author Five", "Author Six"]
    payload = {
        "channel_name": "research-feed",
        "discussion_channel_name": "research",
        "discussion_duration_hours": 168,
        "window": {"start_utc": "2026-12-01T21:30:00+00:00", "end_utc": "2026-12-08T21:30:00+00:00"},
        "limit": 5,
        "items": [
            _make_item("2612.00010", 1, flames=5, msgs=2, authors=many_authors).model_dump(),
            _make_item(
                "2612.00099", 2, flames=4, msgs=0,
                license_uri="http://creativecommons.org/licenses/by-nc-nd/4.0/",
                license_display="CC BY-NC-ND", onr_tier="Silver",
            ).model_dump(),
            _make_item("2612.00012", 3, flames=1, msgs=0).model_dump(),
        ],
    }

    slides = tpl.build_slides(payload, theme, discord_url="https://discord.gg/Xr5jzTQSpC")
    assert [name for name, _, _ in slides] == ["00_intro", "01_paper", "02_paper", "99_cta"]
    assert "width:1080px;height:1920px" in slides[0][1]
    assert f"top:{tpl.SAFE_TOP}px;left:{tpl.SAFE_LEFT}px;right:{tpl.SAFE_RIGHT}px" in slides[0][1]
    assert "Weekly Top 2" in slides[0][1]
    assert "2612.00099" not in slides[0][1]
    for author in many_authors:
        assert author in slides[0][1]
        assert author in slides[1][1]
    assert "#2<small>/ 2</small>" in slides[2][1]
    assert "Link in description" in slides[3][1]
    assert "#research" in slides[3][1]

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
    assert [dur for _, dur in rendered] == [4.5, 5.8, 5.8, 4.5]
