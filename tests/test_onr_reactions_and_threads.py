import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, call, patch
import discord

import config
from cogs.onr_research import ONRResearchCog
from models.onr import ArxivPaper, ONRState
from pipeline.onr.orchestrator import (
    open_active_thread,
    post_paper_to_channel,
    process_state_machine,
    run_sync_pipeline,
)


def _make_paper(arxiv_id: str = "2612.00001") -> ArxivPaper:
    return ArxivPaper(
        arxiv_id=arxiv_id,
        title="Test Paper",
        summary="Summary text for testing.",
        authors=["Alice Smith"],
        published_date="2026-12-10T00:00:00Z",
        url=f"https://arxiv.org/abs/{arxiv_id}",
        pdf_url=f"https://arxiv.org/pdf/{arxiv_id}",
        license="http://creativecommons.org/licenses/by/4.0/",
        is_open_license=True,
        submitted_by="auto",
    )


def _make_reaction(emoji: str, count: int, me: bool = True) -> MagicMock:
    r = MagicMock()
    r.emoji = emoji
    r.count = count
    r.me = me

    async def empty_users():
        if False:
            yield None

    r.users = empty_users
    return r


def test_post_paper_to_channel_adds_flame_and_speech_balloon_instructions():
    paper = _make_paper()
    disc_chan = MagicMock(spec=discord.TextChannel)
    disc_chan.id = 1424511666426745023
    disc_chan.mention = "<#1424511666426745023>"

    mock_msg = MagicMock()
    mock_msg.id = 5001
    mock_msg.add_reaction = AsyncMock()

    feed_chan = MagicMock(spec=discord.TextChannel)
    feed_chan.id = 1523656172631101510
    feed_chan.guild = MagicMock(spec=discord.Guild)
    feed_chan.send = AsyncMock(return_value=mock_msg)

    with patch.object(config, "ONR_DISCUSSION_CHANNEL", 1424511666426745023), \
         patch("pipeline.onr.orchestrator.resolve_text_channel", return_value=disc_chan), \
         patch("pipeline.onr.orchestrator.onr_stats_store.put_async", AsyncMock()):
        asyncio.run(post_paper_to_channel(feed_chan, paper))

    sent_embed = feed_chan.send.await_args.kwargs["embed"]
    assert "🔥" in sent_embed.description
    assert "💬" in sent_embed.description
    assert "like this paper" in sent_embed.description
    assert "create comments" in sent_embed.description
    assert "<#1424511666426745023>" in sent_embed.description
    assert "threshold" not in sent_embed.description.lower()
    assert mock_msg.add_reaction.call_args_list == [call("🔥"), call("💬")]


def test_run_sync_pipeline_does_not_post_daily_digest():
    paper = _make_paper()
    feed_chan = MagicMock(spec=discord.TextChannel)
    feed_chan.id = 1523656172631101510
    disc_chan = MagicMock(spec=discord.TextChannel)
    disc_chan.id = 1424511666426745023
    disc_chan.send = AsyncMock()

    mock_guild = MagicMock(spec=discord.Guild)
    mock_bot = MagicMock()
    mock_bot.get_guild.return_value = mock_guild

    def fake_resolve(guild, identifier, fallback_name=None):
        if identifier == 1523656172631101510:
            return feed_chan
        if identifier == 1424511666426745023:
            return disc_chan
        return None

    with patch.object(config, "DISCORD_GUILD_ID", 999), \
         patch.object(config, "ONR_RESEARCH_CHANNEL", 1523656172631101510), \
         patch.object(config, "ONR_DIGEST_CHANNELS", [1424511666426745023]), \
         patch("pipeline.onr.orchestrator.resolve_text_channel", side_effect=fake_resolve), \
         patch("pipeline.onr.orchestrator.fetch_and_filter_new_papers", AsyncMock(return_value=[paper])), \
         patch("pipeline.onr.orchestrator.post_paper_to_channel", AsyncMock(return_value=MagicMock())), \
         patch("pipeline.onr.orchestrator.process_state_machine", AsyncMock(return_value=0)):
        posted, updated = asyncio.run(run_sync_pipeline(mock_bot))

    assert posted == 1
    assert updated == 0
    disc_chan.send.assert_not_called()


def test_open_active_thread_uses_research_channel_and_includes_promo_notice():
    paper = _make_paper()
    state = ONRState(
        arxiv_id=paper.arxiv_id,
        status="proposed",
        message_id=5001,
        proposed_at=datetime.now(timezone.utc).isoformat(),
    )

    feed_chan = MagicMock(spec=discord.TextChannel)
    feed_chan.id = 1523656172631101510

    disc_chan = MagicMock(spec=discord.TextChannel)
    disc_chan.id = 1424511666426745023
    disc_chan.name = "research"

    mock_thread = MagicMock()
    mock_thread.id = 999888
    mock_thread.mention = "<#999888>"
    mock_thread.jump_url = "https://discord.com/channels/1044548629622439977/999888"
    mock_thread.send = AsyncMock()
    disc_chan.create_thread = AsyncMock(return_value=mock_thread)

    mock_guild = MagicMock(spec=discord.Guild)
    mock_msg = MagicMock()
    mock_msg.channel = feed_chan
    mock_msg.guild = mock_guild
    mock_msg.jump_url = "https://discord.com/channels/1044548629622439977/1523656172631101510/5001"
    mock_msg.embeds = [discord.Embed(title="Test Paper")]
    mock_msg.edit = AsyncMock()
    mock_msg.create_thread = AsyncMock()
    mock_msg.reactions = []

    opener = MagicMock(bot=False, id=42, name="alice", mention="<@42>", send=AsyncMock())

    def fake_resolve(guild, identifier, fallback_name=None):
        if identifier == 1424511666426745023:
            return disc_chan
        return None

    with patch.object(config, "ONR_DISCUSSION_CHANNEL", 1424511666426745023), \
         patch("pipeline.onr.orchestrator.resolve_text_channel", side_effect=fake_resolve), \
         patch("pipeline.onr.orchestrator.onr_stats_store.put_async", AsyncMock()):
        asyncio.run(open_active_thread(state, mock_msg, paper, fires=3, opener=opener))

    disc_chan.create_thread.assert_awaited_once_with(
        name="Discussion: Test Paper",
        type=discord.ChannelType.public_thread,
        auto_archive_duration=10080,
    )
    mock_msg.create_thread.assert_not_called()

    sent_content = mock_thread.send.await_args.kwargs["content"]
    assert "published online" in sent_content
    assert "promote Open Neuromorphic (ONM) and the research" in sent_content
    assert state.status == "active"
    assert state.thread_id == 999888
    assert state.thumbs_up == 3
    opener.send.assert_awaited_once()
    mock_msg.edit.assert_awaited_once()


def test_on_raw_reaction_add_flame_does_not_open_and_speech_balloon_opens():
    paper = _make_paper()
    state = ONRState(
        arxiv_id=paper.arxiv_id,
        status="proposed",
        message_id=5001,
        proposed_at=datetime.now(timezone.utc).isoformat(),
    )

    feed_chan = MagicMock(spec=discord.TextChannel)
    feed_chan.id = 1523656172631101510

    mock_msg = MagicMock()
    mock_msg.reactions = [_make_reaction("🔥", 11, me=True), _make_reaction("💬", 1, me=True)]
    feed_chan.fetch_message = AsyncMock(return_value=mock_msg)

    mock_guild = MagicMock(spec=discord.Guild)
    mock_guild.get_channel.return_value = feed_chan
    human = MagicMock(bot=False, id=42, name="alice")
    mock_guild.get_member.return_value = human

    mock_bot = MagicMock()
    mock_bot.user = MagicMock(id=1000)
    mock_bot.get_guild.return_value = mock_guild

    with patch("discord.ext.tasks.Loop.start"):
        cog = ONRResearchCog(mock_bot)

    flame_payload = MagicMock(
        emoji=discord.PartialEmoji(name="🔥"),
        user_id=42,
        channel_id=1523656172631101510,
        message_id=5001,
        member=human,
    )
    speech_payload = MagicMock(
        emoji=discord.PartialEmoji(name="💬"),
        user_id=42,
        channel_id=1523656172631101510,
        message_id=5001,
        member=human,
    )
    bot_payload = MagicMock(
        emoji=discord.PartialEmoji(name="💬"),
        user_id=1000,
        channel_id=1523656172631101510,
        message_id=5001,
        member=None,
    )

    mock_open = AsyncMock()
    mock_put = AsyncMock()

    with patch.object(config, "DISCORD_GUILD_ID", 999), \
         patch.object(config, "ONR_RESEARCH_CHANNEL", 1523656172631101510), \
         patch("cogs.onr_research.onr_stats_store.list_all_async", AsyncMock(return_value=[state])), \
         patch("cogs.onr_research.onr_stats_store.put_async", mock_put), \
         patch("cogs.onr_research.onr_papers_store.get_async", AsyncMock(return_value=paper)), \
         patch("cogs.onr_research.open_active_thread", mock_open):
        asyncio.run(cog.on_raw_reaction_add(flame_payload))
        mock_open.assert_not_called()
        assert state.thumbs_up == 10
        mock_put.assert_awaited_once()

        asyncio.run(cog.on_raw_reaction_add(bot_payload))
        mock_open.assert_not_called()

        asyncio.run(cog.on_raw_reaction_add(speech_payload))
        mock_open.assert_awaited_once_with(state, mock_msg, paper, 10, opener=human)


def test_process_state_machine_speech_balloon_trigger_and_preserves_flames_on_expiry():
    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(days=1)).isoformat()
    old_ts = (now - timedelta(days=10)).isoformat()

    state_a = ONRState(arxiv_id="2612.00001", status="proposed", message_id=101, proposed_at=recent_ts)
    state_b = ONRState(arxiv_id="2612.00002", status="proposed", message_id=102, proposed_at=recent_ts)
    state_c = ONRState(arxiv_id="2612.00003", status="proposed", message_id=103, proposed_at=old_ts)

    paper_a = _make_paper("2612.00001")
    paper_b = _make_paper("2612.00002")
    paper_c = _make_paper("2612.00003")
    papers = {p.arxiv_id: p for p in (paper_a, paper_b, paper_c)}

    msg_a = MagicMock(reactions=[_make_reaction("🔥", 6, me=True), _make_reaction("💬", 1, me=True)])
    msg_b = MagicMock(reactions=[_make_reaction("🔥", 1, me=True), _make_reaction("💬", 2, me=True)])
    msg_c = MagicMock(
        reactions=[_make_reaction("🔥", 5, me=True), _make_reaction("💬", 1, me=True)],
        embeds=[discord.Embed(title="Expired Paper")],
        edit=AsyncMock(),
        clear_reaction=AsyncMock(),
        clear_reactions=AsyncMock(),
    )
    msgs = {101: msg_a, 102: msg_b, 103: msg_c}

    feed_chan = MagicMock(spec=discord.TextChannel)
    feed_chan.guild = MagicMock(spec=discord.Guild)
    feed_chan.fetch_message = AsyncMock(side_effect=lambda mid: msgs[mid])

    mock_open = AsyncMock()
    mock_put = AsyncMock()

    with patch.object(config, "ONR_PROPOSAL_DAYS", 7), \
         patch("pipeline.onr.orchestrator.onr_stats_store.list_all_async", AsyncMock(return_value=[state_a, state_b, state_c])), \
         patch("pipeline.onr.orchestrator.onr_stats_store.put_async", mock_put), \
         patch("pipeline.onr.orchestrator.onr_papers_store.get_async", AsyncMock(side_effect=lambda k: papers[k])), \
         patch("pipeline.onr.orchestrator.open_active_thread", mock_open):
        processed = asyncio.run(process_state_machine(feed_chan))

    assert processed == 3
    assert state_a.thumbs_up == 5
    mock_open.assert_awaited_once_with(state_b, msg_b, paper_b, 0)
    assert state_c.status == "expired"
    assert state_c.thumbs_up == 4
    msg_c.clear_reaction.assert_awaited_once_with("💬")
    msg_c.clear_reactions.assert_not_called()
