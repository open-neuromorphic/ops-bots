import discord
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
from calendar import monthrange
import logging
import config
from context_engine.formatter import scan_and_redact
from services.entity_lookup import resolve_discord_author
from utils.discord_utils import resolve_text_channel

logger = logging.getLogger(__name__)

MAX_HISTORY_MESSAGES = 25000


def _month_bounds_utc(month_str: str) -> tuple[datetime, datetime]:
    year, month = map(int, month_str.split("-"))
    start_date = datetime(year, month, 1, tzinfo=timezone.utc)
    _, last_day = monthrange(year, month)
    end_date = datetime(year, month, last_day, 23, 59, 59, tzinfo=timezone.utc)
    return start_date, end_date


def _shift_month(year: int, month: int, delta: int) -> str:
    idx = (year * 12 + (month - 1)) - delta
    return f"{idx // 12:04d}-{(idx % 12) + 1:02d}"


async def fetch_monthly_channel_history(channel_key: str, month_str: str, force_refresh: bool = False,
                                        bot_client: discord.Client = None) -> Path:
    """
    Fetches a specific month of channel history (including threads) and caches it to disk.
    """
    target_channel_conf = next((c for c in config.DISCORD_CHANNELS if c.key == channel_key), None)
    if not target_channel_conf:
        raise ValueError(f"Unknown discord channel key: '{channel_key}'. Check config.DISCORD_CHANNELS.")

    start_date, end_date = _month_bounds_utc(month_str)

    out_dir = Path(config.DISCORD_LOGS_DIR) / channel_key
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{month_str}.txt"

    if out_path.exists() and not force_refresh:
        logger.info(f"Monthly cache for {channel_key} ({month_str}) already exists. Skipping download.")
        return out_path

    target_label = target_channel_conf.channel_name or str(target_channel_conf.channel_id or channel_key)
    logger.info(f"Fetching live Discord history for '{target_label}' ({month_str})...")

    async def _do_fetch(client: discord.Client) -> tuple[list[tuple[datetime, str]], str]:
        collected: list[tuple[datetime, str]] = []
        guild = client.get_guild(config.DISCORD_GUILD_ID)
        if not guild:
            raise ValueError(f"Bot is not in the guild {config.DISCORD_GUILD_ID}")

        channel = resolve_text_channel(guild, target_channel_conf.channel_id, target_channel_conf.channel_name)
        if not channel:
            raise ValueError(f"Channel '{target_label}' not found.")

        logger.info(f"Fetching main channel messages for #{channel.name}...")
        async for message in channel.history(after=start_date, before=end_date, limit=MAX_HISTORY_MESSAGES,
                                             oldest_first=True):
            if message.author.bot or not message.clean_content.strip():
                continue
            safe_content, _ = scan_and_redact(message.clean_content)
            ts = message.created_at.strftime('%Y-%m-%d %H:%M')
            author_resolved = resolve_discord_author(message.author.name)
            collected.append((message.created_at, f"[{ts}] {author_resolved}: {safe_content}"))

        logger.info(f"Fetching active threads for #{channel.name}...")
        for thread in channel.threads:
            if len(collected) >= MAX_HISTORY_MESSAGES:
                break
            async for message in thread.history(after=start_date, before=end_date, limit=None, oldest_first=True):
                if len(collected) >= MAX_HISTORY_MESSAGES:
                    break
                if message.author.bot or not message.clean_content.strip():
                    continue
                safe_content, _ = scan_and_redact(message.clean_content)
                ts = message.created_at.strftime('%Y-%m-%d %H:%M')
                author_resolved = resolve_discord_author(message.author.name)
                collected.append((message.created_at, f"[{ts}] {author_resolved} (in thread #{thread.name}): {safe_content}"))

        logger.info(f"Fetching archived threads for #{channel.name}...")
        # `before` filters on the archive date, not on messages: a thread used this month but archived
        # after month end must still be read, so walk from the newest archive and skip later threads.
        async for thread in channel.archived_threads(limit=None):
            if len(collected) >= MAX_HISTORY_MESSAGES:
                break
            if thread.archive_timestamp and thread.archive_timestamp < start_date:
                break
            if thread.created_at and thread.created_at > end_date:
                continue
            async for message in thread.history(after=start_date, before=end_date, limit=None, oldest_first=True):
                if len(collected) >= MAX_HISTORY_MESSAGES:
                    break
                if message.author.bot or not message.clean_content.strip():
                    continue
                safe_content, _ = scan_and_redact(message.clean_content)
                ts = message.created_at.strftime('%Y-%m-%d %H:%M')
                author_resolved = resolve_discord_author(message.author.name)
                collected.append((message.created_at, f"[{ts}] {author_resolved} (in thread #{thread.name}): {safe_content}"))

        if len(collected) >= MAX_HISTORY_MESSAGES:
            logger.warning(
                f"Reached MAX_HISTORY_MESSAGES ({MAX_HISTORY_MESSAGES}) for #{channel.name}. History truncated.")

        return collected, channel.name

    collected_items: list[tuple[datetime, str]] = []
    resolved_channel_name = target_label

    if bot_client:
        logger.info("Using active bot client for fetch.")
        collected_items, resolved_channel_name = await _do_fetch(bot_client)
    else:
        logger.info("Spawning temporary client for fetch.")
        token = os.getenv('DISCORD_BOT_TOKEN') or os.getenv('DISCORD_TOKEN_SCRIBE') or os.getenv(
            'DISCORD_TOKEN_UNIFIED')
        if not token:
            raise ValueError("No valid Discord token found in environment variables.")

        intents = discord.Intents.default()
        intents.message_content = True
        temp_client = discord.Client(intents=intents)
        fetch_error: Exception | None = None

        @temp_client.event
        async def on_ready():
            try:
                nonlocal collected_items, resolved_channel_name, fetch_error
                collected_items, resolved_channel_name = await _do_fetch(temp_client)
            except Exception as e:
                fetch_error = e
            finally:
                await temp_client.close()

        async with temp_client:
            await temp_client.start(token)
        if fetch_error:
            # Stop here: writing the file would cache "No messages found" for a month that was never read.
            raise fetch_error

    collected_items.sort(key=lambda item: item[0])
    collected_messages = [line for _, line in collected_items]

    tmp_path = out_path.with_suffix(".tmp")
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.write(f"--- DISCORD LOG: #{resolved_channel_name} ({month_str}) ---\n\n")
        f.write("\n\n".join(collected_messages))
        if len(collected_messages) >= MAX_HISTORY_MESSAGES:
            f.write(
                "\n\n[SYSTEM WARNING: Maximum message capacity reached. Data truncated to prevent memory exhaustion.]")
        if not collected_messages:
            f.write("*No messages found for this period.*")
    os.replace(tmp_path, out_path)

    logger.info(f"Saved {len(collected_messages)} messages to {out_path}")
    return out_path


async def sync_recent_discord_months(
    bot_client: discord.Client = None,
    lookback_months: int = 6,
    now: datetime | None = None,
) -> tuple[int, list[str]]:
    """
    Refreshes current_month plus any unfinalized prior months (mtime < month_end + 1h UTC)
    and missing immediately-prior month files across all configured Discord channels.
    """
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    candidate_months = [_shift_month(ref.year, ref.month, d) for d in range(max(1, lookback_months) + 1)]
    current_month = candidate_months[0]
    prev_month = candidate_months[1] if len(candidate_months) > 1 else None

    synced_count = 0
    errors: list[str] = []

    for chan in config.DISCORD_CHANNELS:
        chan_dir = Path(config.DISCORD_LOGS_DIR) / chan.key
        for month_str in candidate_months:
            file_path = chan_dir / f"{month_str}.txt"
            if month_str == current_month:
                should_fetch = True
            else:
                _, month_end = _month_bounds_utc(month_str)
                finalized_cutoff = (month_end + timedelta(hours=1)).timestamp()
                if month_str == prev_month and not file_path.exists():
                    should_fetch = True
                elif file_path.exists() and file_path.stat().st_mtime < finalized_cutoff:
                    should_fetch = True
                else:
                    should_fetch = False

            if not should_fetch:
                continue

            try:
                await fetch_monthly_channel_history(
                    chan.key, month_str, force_refresh=True, bot_client=bot_client
                )
                synced_count += 1
            except Exception as e:
                logger.error(f"Failed to fetch {chan.key} ({month_str}): {e}")
                errors.append(f"{chan.key} ({month_str}): {e}")

    return synced_count, errors
