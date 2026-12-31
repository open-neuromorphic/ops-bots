import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import config
from pipeline.ingest import discord_history


def _dt(month, day):
    return datetime(2026, month, day, 12, tzinfo=timezone.utc)


def _message(text, month, day):
    return SimpleNamespace(
        author=SimpleNamespace(bot=False, name="alice"), clean_content=text, created_at=_dt(month, day)
    )


class FakeSource:
    def __init__(self, name, messages, created_at=None, archive_timestamp=None):
        self.name = name
        self.messages = messages
        self.created_at = created_at
        self.archive_timestamp = archive_timestamp
        self.threads = []
        self.archived = []
        self.history_calls = 0

    async def history(self, after, before, limit=None, oldest_first=True):
        self.history_calls += 1
        for message in self.messages:
            if after < message.created_at < before:
                yield message

    async def archived_threads(self, limit=100, before=None):
        # Same contract as discord.py: `before` applies to the archive date, newest first.
        for thread in sorted(self.archived, key=lambda t: t.archive_timestamp, reverse=True):
            if before is None or thread.archive_timestamp < before:
                yield thread


@pytest.fixture
def channel(tmp_path, monkeypatch):
    chan = FakeSource("general", [_message("in channel", 11, 10)])
    source = config.DiscordChannelSource(key="general", channel_name="general", category_tag="general")
    monkeypatch.setattr(config, "DISCORD_LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(config, "DISCORD_CHANNELS", [source])
    monkeypatch.setattr(discord_history, "resolve_text_channel", lambda *a: chan)
    monkeypatch.setattr(discord_history, "resolve_discord_author", lambda name: name)
    return chan


def test_thread_archived_after_month_end_is_included(channel):
    later = FakeSource("later", [], created_at=_dt(12, 2), archive_timestamp=_dt(12, 20))
    active = FakeSource("vote", [_message("in thread", 11, 28)], created_at=_dt(11, 28), archive_timestamp=_dt(12, 5))
    old = FakeSource("old", [], created_at=_dt(9, 1), archive_timestamp=_dt(10, 1))
    channel.archived = [later, active, old]
    client = SimpleNamespace(get_guild=lambda _id: object())

    path = asyncio.run(
        discord_history.fetch_monthly_channel_history("general", "2026-11", force_refresh=True, bot_client=client)
    )

    text = path.read_text(encoding="utf-8")
    assert "in channel" in text
    assert "(in thread #vote): in thread" in text
    assert later.history_calls == 0
    assert old.history_calls == 0


def test_failed_temporary_client_fetch_does_not_write_an_empty_month(channel, tmp_path, monkeypatch):
    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def event(self, handler):
            self.on_ready = handler
            return handler

        async def start(self, token):
            await self.on_ready()

        async def close(self):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        def get_guild(self, _id):
            return None

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "x")
    monkeypatch.setattr(discord_history.discord, "Client", FakeClient)

    with pytest.raises(ValueError, match="not in the guild"):
        asyncio.run(discord_history.fetch_monthly_channel_history("general", "2026-11"))
    assert not (tmp_path / "general" / "2026-11.txt").exists()
