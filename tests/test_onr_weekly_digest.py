import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import discord

from models.onr import ArxivPaper, ONRState, WeeklyTopPaperItem
from pipeline.onr.weekly_digest import (
    build_weekly_top_papers_export,
    format_authors_display,
    rank_weekly_items,
)


def _make_item(arxiv_id: str, flames: int, msgs: int = 0, proposed_at: str = "2026-12-01T00:00:00+00:00") -> WeeklyTopPaperItem:
    return WeeklyTopPaperItem(
        arxiv_id=arxiv_id,
        title=f"Paper {arxiv_id}",
        authors=["Alice Smith"],
        authors_display="Alice Smith",
        abstract="Abstract",
        url=f"https://arxiv.org/abs/{arxiv_id}",
        published_date="2026-12-01T00:00:00Z",
        license="http://creativecommons.org/licenses/by/4.0/",
        license_display="CC BY",
        onr_tier="Gold",
        poster="auto",
        proposed_at=proposed_at,
        status="proposed",
        message_id=100,
        flame_count=flames,
        thread_messages=msgs,
        participant_count=0,
        engagement_display=f"🔥 {flames} Votes | 💬 {msgs} Comments",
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
        _make_item("p4", flames=1, msgs=0),
    ]
    ranked = rank_weekly_items(items, limit=2)
    assert [i.arxiv_id for i in ranked] == ["p3", "p2"]
    assert [i.rank for i in ranked] == [1, 2]


def test_build_weekly_export_excludes_bot_and_filters_window():
    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(days=2)).isoformat()
    old_ts = (now - timedelta(days=10)).isoformat()

    states = [
        ONRState(arxiv_id="latest_paper", status="proposed", message_id=1, proposed_at=recent_ts),
        ONRState(arxiv_id="2612.00001", status="proposed", message_id=101, proposed_at=recent_ts, thumbs_up=0),
        ONRState(arxiv_id="2612.00002", status="submitted", message_id=102, proposed_at=recent_ts, thumbs_up=99),
        ONRState(arxiv_id="2612.00003", status="expired", message_id=103, proposed_at=old_ts, thumbs_up=10),
    ]
    papers = {
        "2612.00001": ArxivPaper(
            arxiv_id="2612.00001",
            title="Spiking $x_1$ Test",
            summary="Summary text",
            authors=["Alice", "Bob"],
            published_date="2026-12-06T00:00:00Z",
            url="https://arxiv.org/abs/2612.00001",
            pdf_url="https://arxiv.org/pdf/2612.00001",
            license="http://creativecommons.org/licenses/by/4.0/",
            is_open_license=True,
            submitted_by="auto",
        )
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

    mock_msg = MagicMock()
    mock_msg.reactions = [fire_reaction]

    mock_channel = MagicMock(spec=discord.TextChannel)
    mock_channel.id = 555
    mock_channel.name = "research-feed"
    mock_channel.fetch_message = AsyncMock(return_value=mock_msg)

    mock_guild = MagicMock(spec=discord.Guild)
    mock_guild.id = 999

    with patch("pipeline.onr.weekly_digest.resolve_text_channel", return_value=mock_channel), \
         patch("pipeline.onr.weekly_digest.onr_stats_store.list_all_async", AsyncMock(return_value=states)), \
         patch("pipeline.onr.weekly_digest.onr_papers_store.get_async", AsyncMock(side_effect=lambda k: papers.get(k))):
        export = asyncio.run(build_weekly_top_papers_export(mock_guild, days=7, limit=5))

    assert export.total_candidates_in_window == 1
    assert len(export.items) == 1
    assert export.items[0].arxiv_id == "2612.00001"
    assert export.items[0].title == "Spiking x₁ Test"
    assert export.items[0].flame_count == 2
    assert export.items[0].message_url == "https://discord.com/channels/999/555/101"