import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo
import discord

import config
from models.onr import ArxivPaper, ONRState, WeeklyTopPaperItem
from pipeline.onr.weekly_digest import (
    build_weekly_top_papers_export,
    format_authors_display,
    get_tuesday_cohort_bounds,
    rank_weekly_items,
)
from pipeline.video.formats import get_format
from pipeline.video.slides_common import load_theme


def _make_item(
    arxiv_id: str,
    flames: int,
    msgs: int = 0,
    proposed_at: str = "2026-12-01T00:00:00+00:00",
    license_uri: str = "http://creativecommons.org/licenses/by/4.0/",
    license_display: str = "CC BY",
    onr_tier: str = "Gold",
    authors: list[str] | None = None,
) -> WeeklyTopPaperItem:
    auth_list = authors or ["Alice Smith"]
    return WeeklyTopPaperItem(
        arxiv_id=arxiv_id,
        title=f"Paper {arxiv_id}",
        authors=auth_list,
        authors_display=format_authors_display(auth_list),
        abstract="Abstract",
        url=f"https://arxiv.org/abs/{arxiv_id}",
        published_date="2026-12-01T00:00:00Z",
        license=license_uri,
        license_display=license_display,
        onr_tier=onr_tier,
        poster="auto",
        proposed_at=proposed_at,
        status="proposed",
        message_id=100,
        flame_count=flames,
        thread_messages=msgs,
        participant_count=0,
        engagement_display=f"🔥 {flames} Votes | 💬 {msgs} Comments",
    )


def _make_paper(
    arxiv_id: str,
    title: str = "Spiking $x_1$ Test",
    license_uri: str = "http://creativecommons.org/licenses/by/4.0/",
) -> ArxivPaper:
    return ArxivPaper(
        arxiv_id=arxiv_id,
        title=title,
        summary="Summary text for neuromorphic paper.",
        authors=["Alice", "Bob"],
        published_date="2026-12-06T00:00:00Z",
        url=f"https://arxiv.org/abs/{arxiv_id}",
        pdf_url=f"https://arxiv.org/pdf/{arxiv_id}",
        license=license_uri,
        is_open_license=True,
        submitted_by="auto",
    )


def test_format_authors_display():
    assert format_authors_display([]) == "Unknown"
    assert format_authors_display(["Alice", "Bob"]) == "Alice, Bob"
    assert format_authors_display(["Alice", "Bob", "Carol", "Dave"]) == "Alice, et al."


def test_rank_weekly_items_sorts_and_limits():
    items = [
        _make_item("p1", flames=2, msgs=1),
        _make_item("p2", flames=5, msgs=0),
        _make_item("p3", flames=5, msgs=3),
        _make_item("p4", flames=0, msgs=0),
    ]
    ranked = rank_weekly_items(items, limit=4)
    assert [i.arxiv_id for i in ranked] == ["p3", "p2", "p1", "p4"]
    assert [i.rank for i in ranked] == [1, 2, 3, 4]


def test_build_weekly_export_excludes_bot_nc_nd_and_filters_window():
    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(days=2)).isoformat()
    old_ts = (now - timedelta(days=10)).isoformat()

    states = [
        ONRState(arxiv_id="latest_paper", status="proposed", message_id=1, proposed_at=recent_ts),
        ONRState(arxiv_id="2612.00001", status="proposed", message_id=101, proposed_at=recent_ts, thumbs_up=0),
        ONRState(arxiv_id="2612.00002", status="submitted", message_id=102, proposed_at=recent_ts, thumbs_up=99),
        ONRState(arxiv_id="2612.00003", status="expired", message_id=103, proposed_at=old_ts, thumbs_up=10),
        ONRState(arxiv_id="2612.00004", status="proposed", message_id=104, proposed_at=recent_ts, thumbs_up=20),
        ONRState(arxiv_id="2612.00005", status="proposed", message_id=105, proposed_at=recent_ts, thumbs_up=15),
        ONRState(arxiv_id="2612.00006", status="proposed", message_id=106, proposed_at=recent_ts, thumbs_up=12),
        ONRState(arxiv_id="2612.00007", status="proposed", message_id=107, proposed_at=recent_ts, thumbs_up=1),
    ]
    papers = {
        "2612.00001": _make_paper("2612.00001", license_uri="http://creativecommons.org/licenses/by/4.0/"),
        "2612.00004": _make_paper("2612.00004", "NC Paper", "http://creativecommons.org/licenses/by-nc/4.0/"),
        "2612.00005": _make_paper("2612.00005", "ND Paper", "http://creativecommons.org/licenses/by-nd/4.0/"),
        "2612.00006": _make_paper("2612.00006", "NC-SA Paper", "http://creativecommons.org/licenses/by-nc-sa/4.0/"),
        "2612.00007": _make_paper("2612.00007", "BY-SA Paper", "http://creativecommons.org/licenses/by-sa/4.0/"),
    }

    bot_user = MagicMock(bot=True, name="ONMBot")
    human_1 = MagicMock(bot=False, name="axel")
    human_2 = MagicMock(bot=False, name="justin")

    async def fake_users():
        for u in (bot_user, human_1, human_2):
            yield u

    fire_reaction = MagicMock()
    fire_reaction.emoji = "🔥"
    fire_reaction.count = 3
    fire_reaction.me = True
    fire_reaction.users = fake_users

    mock_msg = MagicMock(reactions=[fire_reaction])
    mock_channel = MagicMock(spec=discord.TextChannel, id=555)
    mock_channel.name = "research-feed"
    mock_channel.fetch_message = AsyncMock(return_value=mock_msg)

    mock_guild = MagicMock(spec=discord.Guild, id=999)
    mock_disc = MagicMock()
    mock_disc.name = "research"

    with patch("pipeline.onr.weekly_digest.resolve_text_channel", return_value=mock_channel), \
         patch("pipeline.onr.weekly_digest.resolve_discussion_channel", return_value=mock_disc), \
         patch("pipeline.onr.weekly_digest.onr_stats_store.list_all_async", AsyncMock(return_value=states)), \
         patch("pipeline.onr.weekly_digest.onr_papers_store.get_async", AsyncMock(side_effect=lambda k: papers.get(k))):
        export = asyncio.run(build_weekly_top_papers_export(mock_guild, days=7, limit=5))

    assert export.total_candidates_in_window == 2
    assert export.discussion_duration_hours == config.ONR_DISCUSSION_HOURS
    assert {it.arxiv_id for it in export.items} == {"2612.00001", "2612.00007"}
    by_id = {it.arxiv_id: it for it in export.items}
    assert by_id["2612.00001"].title == "Spiking x₁ Test"
    assert by_id["2612.00001"].flame_count == 2
    assert by_id["2612.00001"].message_url == "https://discord.com/channels/999/555/101"
    assert by_id["2612.00007"].license_display == "CC BY-SA"


def test_tuesday_cohort_bounds_and_zero_vote_backfill():
    la = ZoneInfo("America/Los_Angeles")
    tue_after = datetime(2026, 12, 15, 13, 5, tzinfo=la)
    start_utc, end_utc, edition_id = get_tuesday_cohort_bounds(tue_after)
    assert edition_id == "2026-12-15"
    assert start_utc == datetime(2026, 12, 1, 13, 30, tzinfo=la).astimezone(timezone.utc)
    assert end_utc == datetime(2026, 12, 8, 13, 30, tzinfo=la).astimezone(timezone.utc)

    _, _, fri_ed = get_tuesday_cohort_bounds(datetime(2026, 12, 18, 16, 0, tzinfo=la))
    _, _, tue_morning_ed = get_tuesday_cohort_bounds(datetime(2026, 12, 15, 10, 0, tzinfo=la))
    assert fri_ed == "2026-12-15"
    assert tue_morning_ed == "2026-12-08"

    states = [
        ONRState(arxiv_id="2612.00010", status="expired", message_id=10, proposed_at=datetime(2026, 12, 8, 13, 1, tzinfo=la).isoformat(), thumbs_up=5),
        ONRState(arxiv_id="2612.00011", status="completed", message_id=11, proposed_at=datetime(2026, 12, 4, 13, 0, tzinfo=la).isoformat(), thumbs_up=2, thread_messages=3),
        ONRState(arxiv_id="2612.00012", status="expired", message_id=12, proposed_at=datetime(2026, 12, 5, 13, 0, tzinfo=la).isoformat(), thumbs_up=0, thread_messages=1),
        ONRState(arxiv_id="2612.00013", status="expired", message_id=13, proposed_at=datetime(2026, 12, 3, 13, 0, tzinfo=la).isoformat(), thumbs_up=0),
        ONRState(arxiv_id="2612.00014", status="proposed", message_id=14, proposed_at=datetime(2026, 12, 9, 13, 0, tzinfo=la).isoformat(), thumbs_up=99),
        ONRState(arxiv_id="2612.00015", status="expired", message_id=15, proposed_at=datetime(2026, 12, 1, 13, 1, tzinfo=la).isoformat(), thumbs_up=88),
    ]
    papers = {s.arxiv_id: _make_paper(s.arxiv_id, f"Paper {s.arxiv_id}") for s in states}

    mock_guild = MagicMock(spec=discord.Guild, id=999)
    with patch("pipeline.onr.weekly_digest.resolve_text_channel", return_value=None), \
         patch("pipeline.onr.weekly_digest.resolve_discussion_channel", return_value=None), \
         patch("pipeline.onr.weekly_digest.onr_stats_store.list_all_async", AsyncMock(return_value=states)), \
         patch("pipeline.onr.weekly_digest.onr_papers_store.get_async", AsyncMock(side_effect=lambda k: papers.get(k))):
        export = asyncio.run(
            build_weekly_top_papers_export(
                mock_guild,
                days=7,
                limit=5,
                min_age_days=7,
                start_utc=start_utc,
                end_utc=end_utc,
                now=tue_after,
            )
        )

    assert export.window.min_age_days == 7
    assert [it.arxiv_id for it in export.items] == ["2612.00010", "2612.00011", "2612.00012", "2612.00013"]


def test_linkedin_format_dark_landscape_no_hr_more_authors_and_nc_filter():
    tpl = get_format("linkedin")
    theme = load_theme()
    many_authors = ["Author One", "Author Two", "Author Three", "Author Four", "Author Five", "Author Six"]
    payload = {
        "channel_name": "research-feed",
        "discussion_channel_name": "research",
        "discussion_duration_hours": 168,
        "window": {"start_utc": "2026-12-01T21:30:00+00:00", "end_utc": "2026-12-08T21:30:00+00:00"},
        "limit": 5,
        "items": [
            _make_item("2612.00010", flames=4, msgs=1, authors=many_authors).model_dump() | {"rank": 1},
            _make_item(
                "2612.00099", flames=3, msgs=0,
                license_uri="http://creativecommons.org/licenses/by-nc-nd/4.0/",
                license_display="CC BY-NC-ND", onr_tier="Silver",
            ).model_dump() | {"rank": 2},
            _make_item("2612.00012", flames=0, msgs=0).model_dump() | {"rank": 3},
        ],
    }
    slides = tpl.build_slides(payload, theme, discord_url="https://discord.gg/Xr5jzTQSpC")
    assert [name for name, _, _ in slides] == ["00_intro", "01_paper", "02_paper", "99_cta"]
    assert "Weekly Top 2" in slides[0][1]
    assert ">01<" in slides[0][1] and ">02<" in slides[0][1]
    assert "2612.00099" not in slides[0][1]
    for author in many_authors:
        assert author in slides[0][1]
        assert author in slides[1][1]
    assert "#0e1621" in slides[0][1] and "#dce7f3" in slides[0][1]
    assert "font-size:30px" in slides[0][1]
    assert "gap:16px" in slides[0][1]
    assert 'class="bg-net"' in slides[0][1]
    assert "<hr" not in slides[0][1].lower()
    assert 'class="rule"' not in slides[0][1]
    assert "border-top" not in slides[0][1]
    assert "border-bottom" not in slides[1][1]
    assert "padding:158px 8px 0" in slides[1][1]
    assert "padding:158px 8px 0" in slides[2][1]
    assert "#2<small>/ 2</small>" in slides[2][1]
    assert "justify-content:center" in slides[3][1]
    assert "#research" in slides[3][1]

    empty_slides = tpl.build_slides({**payload, "items": []}, theme, discord_url="https://discord.gg/Xr5jzTQSpC")
    assert [name for name, _, _ in empty_slides] == ["00_intro", "99_cta"]
    assert "Be the first to vote" in empty_slides[0][1]
