import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import discord

import config
from cogs.onr_research import ManualSubmissionView, ONRResearchCog
from cogs.social_publishing import (
    EditCaptionModal,
    SocialReviewButton,
    post_review_card,
    social_editions_store,
)
from models.onr import ArxivPaper, ONRState, WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from models.social import PlatformPublishState, WeeklyVideoEdition
from pipeline.onr.orchestrator import open_active_thread, process_state_machine


def _make_paper(arxiv_id: str = "2612.00050") -> ArxivPaper:
    return ArxivPaper(
        arxiv_id=arxiv_id,
        title="Reliability Paper",
        summary="Abstract",
        authors=["Alice"],
        published_date="2026-12-10T00:00:00Z",
        url=f"https://arxiv.org/abs/{arxiv_id}",
        pdf_url=f"https://arxiv.org/pdf/{arxiv_id}",
        license="http://creativecommons.org/licenses/by/4.0/",
        is_open_license=True,
    )


def _seed_social(tmp_path, edition_id: str = "2026-12-15") -> WeeklyVideoEdition:
    export = WeeklyTopPapersExport(
        note="test",
        generated_at="2026-12-15T21:05:00+00:00",
        window=WeeklyWindow(days=7, min_age_days=7, start_utc="2026-12-01T21:30:00+00:00", end_utc="2026-12-08T21:30:00+00:00"),
        guild_id=999,
        channel_id=111,
        channel_name="research-feed",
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

    mp4 = tmp_path / f"{edition_id}_linkedin.mp4"
    mp4.write_bytes(b"MP4BYTES")
    ed = WeeklyVideoEdition(
        edition_id=edition_id,
        created_at="2026-12-15T21:05:00+00:00",
        overall_status="pending_approval",
        top5_export_path=str(export_path),
        featured_arxiv_ids=["2612.00010"],
        platforms={
            "linkedin": PlatformPublishState(
                status="pending_approval",
                rendered_mp4_path=str(mp4),
                caption_text="Initial caption",
            )
        },
    )
    social_editions_store.put(edition_id, ed)
    return ed


def _make_admin_interaction():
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
    inter.followup.send = AsyncMock()
    return inter


def test_social_approve_concurrent_clicks_publish_only_once(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "SOCIAL_VIDEOS_DIR", str(tmp_path / "artifacts" / "social_videos"))
    monkeypatch.setattr(config, "LINKEDIN_ACCESS_TOKEN", "tok")
    monkeypatch.setattr(config, "LINKEDIN_AUTHOR_URN", "urn:li:organization:42")
    _seed_social(tmp_path, "2026-12-15")

    publish_calls = 0

    async def slow_publish(**kwargs):
        nonlocal publish_calls
        publish_calls += 1
        await asyncio.sleep(0.05)
        return ("urn:li:video:v1", "urn:li:share:p1", "https://www.linkedin.com/feed/update/urn:li:share:p1/")

    async def _run():
        btn = SocialReviewButton("approve", "2026-12-15", "linkedin", "Approve", discord.ButtonStyle.success)
        i1 = _make_admin_interaction()
        i2 = _make_admin_interaction()
        with patch("cogs.social_publishing.publish_linkedin_video", side_effect=slow_publish):
            await asyncio.gather(btn.callback(i1), btn.callback(i2))
        return i1, i2

    i1, i2 = asyncio.run(_run())
    assert publish_calls == 1
    msgs = [
        (i1.response.send_message.await_args.args[0] if i1.response.send_message.await_count else i1.followup.send.await_args.args[0]),
        (i2.response.send_message.await_args.args[0] if i2.response.send_message.await_count else i2.followup.send.await_args.args[0]),
    ]
    assert any("Published edition" in m for m in msgs)
    assert any(("already in progress" in m.lower()) or ("already published" in m.lower()) for m in msgs)


def test_edit_caption_updates_embed_and_rerender_reuses_thread_and_disables_old_card(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "SOCIAL_VIDEOS_DIR", str(tmp_path / "artifacts" / "social_videos"))
    ed = _seed_social(tmp_path, "2026-12-15")

    src_msg = MagicMock()
    src_msg.edit = AsyncMock()

    async def _run_edit():
        modal = EditCaptionModal("2026-12-15", "linkedin", "Initial caption", src_msg)
        modal.caption_input._value = "Updated LinkedIn caption"
        await modal.on_submit(_make_admin_interaction())

    asyncio.run(_run_edit())
    edit_kwargs = src_msg.edit.await_args.kwargs
    assert "attachments" not in edit_kwargs
    assert "Updated LinkedIn caption" in edit_kwargs["embed"].description

    old_review_msg = MagicMock(edit=AsyncMock())
    new_review_msg = MagicMock(id=8888)
    existing_thread = MagicMock(id=6666, archived=False)
    existing_thread.fetch_message = AsyncMock(return_value=old_review_msg)
    existing_thread.send = AsyncMock(return_value=new_review_msg)

    starter_msg = MagicMock(edit=AsyncMock())
    chan = MagicMock(spec=discord.TextChannel)
    chan.guild = MagicMock(filesize_limit=20 * 1024 * 1024)
    chan.guild.get_thread.return_value = existing_thread
    chan.fetch_message = AsyncMock(return_value=starter_msg)
    chan.send = AsyncMock()

    ed.platforms["linkedin"].review_message_id = 7777
    ed.platforms["linkedin"].review_thread_id = 6666
    ed.platforms["linkedin"].review_starter_message_id = 6660
    social_editions_store.put("2026-12-15", ed)

    asyncio.run(post_review_card(chan, ed, platform="linkedin"))

    chan.send.assert_not_awaited()
    existing_thread.fetch_message.assert_awaited_once_with(7777)
    assert all(c.disabled for c in old_review_msg.edit.await_args.kwargs["view"].children)
    existing_thread.send.assert_awaited_once()
    assert len(existing_thread.send.await_args.kwargs["files"]) == 1
    assert social_editions_store.get("2026-12-15").platforms["linkedin"].review_message_id == 8888


def test_manual_submission_view_preserves_singleton_checks_rbac_and_defers():
    async def _run():
        shared_view = ManualSubmissionView()
        embed = discord.Embed(title="Paper")
        embed.set_footer(text="ArXiv ID: 2612.00050")

        unauth = _make_admin_interaction()
        unauth.user.guild_permissions.administrator = False
        assert await shared_view.interaction_check(unauth) is False

        inter = _make_admin_interaction()
        inter.message.embeds = [embed]
        state = ONRState(arxiv_id="2612.00050", status="submitted", message_id=10, proposed_at=datetime.now(timezone.utc).isoformat())
        paper = _make_paper("2612.00050")
        feed_chan = MagicMock(spec=discord.TextChannel, id=555)

        with patch("cogs.onr_research.onr_stats_store.get_async", AsyncMock(return_value=state)), \
             patch("cogs.onr_research.onr_papers_store.get_async", AsyncMock(return_value=paper)), \
             patch("cogs.onr_research.resolve_text_channel", return_value=feed_chan), \
             patch("cogs.onr_research.post_paper_to_channel", AsyncMock()) as mock_post:
            await shared_view.approve.callback(inter)

        inter.response.defer.assert_awaited_once()
        mock_post.assert_awaited_once_with(feed_chan, paper)
        assert all(not c.disabled for c in shared_view.children)
        assert all(c.disabled for c in inter.message.edit.await_args.kwargs["view"].children)

    asyncio.run(_run())


def test_open_active_thread_rechecks_persisted_state_and_state_machine_isolates_forbidden():
    paper = _make_paper("2612.00050")
    stale_state = ONRState(arxiv_id="2612.00050", status="proposed", message_id=100, proposed_at=datetime.now(timezone.utc).isoformat())
    already_active = stale_state.model_copy(update={"status": "active", "thread_id": 777})

    mock_msg = MagicMock(create_thread=AsyncMock())
    with patch("pipeline.onr.orchestrator.onr_stats_store.get_async", AsyncMock(return_value=already_active)):
        asyncio.run(open_active_thread(stale_state, mock_msg, paper, fires=2))
    mock_msg.create_thread.assert_not_awaited()

    old_ts = (datetime.now(timezone.utc) - timedelta(hours=200)).isoformat()
    s1 = ONRState(arxiv_id="2612.00051", status="active", message_id=101, thread_id=901, proposed_at=old_ts, thread_created_at=old_ts)
    s2 = ONRState(arxiv_id="2612.00052", status="proposed", message_id=102, proposed_at=old_ts)
    p1, p2 = _make_paper("2612.00051"), _make_paper("2612.00052")

    msg1 = MagicMock(reactions=[])
    msg2 = MagicMock(reactions=[], embeds=[discord.Embed(title="P2")], edit=AsyncMock(), clear_reaction=AsyncMock())

    feed_chan = MagicMock(spec=discord.TextChannel)
    feed_chan.fetch_message = AsyncMock(side_effect=lambda mid: msg1 if mid == 101 else msg2)
    feed_chan.guild = MagicMock(spec=discord.Guild)
    feed_chan.guild.fetch_channel = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "Missing Access"))

    with patch.object(config, "ONR_DISCUSSION_HOURS", 168), \
         patch.object(config, "ONR_PROPOSAL_DAYS", 7), \
         patch("pipeline.onr.orchestrator.onr_stats_store.list_by_status_async", AsyncMock(return_value=[s1, s2])), \
         patch("pipeline.onr.orchestrator.onr_papers_store.get_async", AsyncMock(side_effect=lambda k: p1 if k == "2612.00051" else p2)), \
         patch("pipeline.onr.orchestrator.onr_stats_store.put_async", AsyncMock()):
        asyncio.run(process_state_machine(feed_chan))

    assert s1.status == "active"
    assert s2.status == "expired"


def test_state_list_attaches_file_when_exceeding_discord_limit():
    many_states = [
        ONRState(arxiv_id=f"2612.{i:05d}", status="proposed", message_id=1000 + i, proposed_at="2026-12-10T00:00:00+00:00")
        for i in range(60)
    ]
    bot = MagicMock()
    with patch("discord.ext.tasks.Loop.start"):
        cog = ONRResearchCog(bot)
    inter = _make_admin_interaction()

    with patch("cogs.onr_research.onr_stats_store.list_by_status_async", AsyncMock(return_value=many_states)):
        asyncio.run(cog.state_list.callback(cog, inter))

    send_kwargs = inter.response.send_message.await_args.kwargs
    assert isinstance(send_kwargs["file"], discord.File)
    assert send_kwargs["file"].filename == "onr_active_states.md"
