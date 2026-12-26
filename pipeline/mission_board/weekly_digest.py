from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import config
from models.social import PlatformPublishState, WeeklyVideoEdition
from pipeline.mission_board.collector import build_weekly_mission_board_export
from services.github import ensure_repo_cache
from services.state_store import TypedStateStore

logger = logging.getLogger(__name__)

social_editions_store = TypedStateStore(WeeklyVideoEdition, "social_editions")


def get_mission_board_edition_bounds(
    reference_dt: datetime | None = None,
    target_weekday: int | None = None,
    window_days: int = 7,
) -> tuple[datetime, datetime, str]:
    """
    Computes DST-safe [edition_date - window_days, edition_date] bounds anchored to
    MISSION_BOARD_SCHEDULE_WEEKDAY (default Thursday) and MISSION_BOARD_SCHEDULE_TIME.
    Returns (start_utc, end_utc, f"mission-{edition_date.isoformat()}").
    """
    tz = ZoneInfo(config.MISSION_BOARD_SCHEDULE_TIMEZONE)
    hour_str, minute_str = config.MISSION_BOARD_SCHEDULE_TIME.split(":")
    sched_tod = dt_time(hour=int(hour_str), minute=int(minute_str))
    weekday = config.MISSION_BOARD_SCHEDULE_WEEKDAY if target_weekday is None else target_weekday

    if reference_dt is None:
        ref_local = datetime.now(tz)
    elif reference_dt.tzinfo is None:
        ref_local = reference_dt.replace(tzinfo=timezone.utc).astimezone(tz)
    else:
        ref_local = reference_dt.astimezone(tz)

    days_since_target = (ref_local.weekday() - weekday) % 7
    edition_date = ref_local.date() - timedelta(days=days_since_target)
    if days_since_target == 0 and ref_local.time() < sched_tod:
        edition_date -= timedelta(days=7)

    end_local = datetime.combine(edition_date, sched_tod, tzinfo=tz)
    start_local = end_local - timedelta(days=window_days)

    return (
        start_local.astimezone(timezone.utc),
        end_local.astimezone(timezone.utc),
        f"mission-{edition_date.isoformat()}",
    )


def collect_recent_mission_board_history(
    exclude_edition_id: str,
    cooldown_weeks: int | None = None,
) -> tuple[set[str], dict[str, int]]:
    """
    Returns (hard_exclude_item_ids, repo_recency_map) from prior non-skipped Mission Board editions.
    repo_recency_map maps lowercase repo -> editions_ago (1 = most recent prior edition, 2 = one before, etc.).
    """
    weeks = int(config.MISSION_BOARD_COOLDOWN_WEEKS if cooldown_weeks is None else cooldown_weeks)
    prior = [
        ed
        for ed in social_editions_store.list_all()
        if ed.series == "mission_board"
        and ed.edition_id != exclude_edition_id
        and ed.overall_status != "skipped"
    ]
    prior.sort(key=lambda e: e.edition_id, reverse=True)

    hard_exclude: set[str] = set()
    repo_recency: dict[str, int] = {}
    for editions_ago, ed in enumerate(prior[: max(0, weeks)], start=1):
        for item_id in ed.featured_item_ids:
            hard_exclude.add(item_id)
            if "#" in item_id:
                repo = item_id.split("#", 1)[0].lower()
                if repo not in repo_recency:
                    repo_recency[repo] = editions_ago
    return hard_exclude, repo_recency


async def ensure_weekly_mission_board_edition(
    now: datetime | None = None,
    force: bool = False,
    limit: int = 5,
    website_dir: Path | None = None,
    refresh_repo_cache: bool = True,
) -> WeeklyVideoEdition | None:
    """
    Scans Collaboration Network + Mission Board repos and queues a WeeklyVideoEdition
    with series="mission_board" in STATE_DIR/social_editions/.
    Returns None if this week's edition already exists and force=False.
    """
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    start_utc, end_utc, edition_id = get_mission_board_edition_bounds(reference_dt=ref)

    if not force:
        existing = await social_editions_store.get_async(edition_id)
        if existing is not None:
            return None

    if refresh_repo_cache and website_dir is None:
        try:
            await ensure_repo_cache(config.PROD_REPO_OWNER, config.PROD_REPO_NAME)
        except Exception as e:
            logger.debug(f"Could not refresh website repo cache for Mission Board scan: {e}")

    hard_exclude, repo_recency = await asyncio.to_thread(
        collect_recent_mission_board_history, edition_id
    )

    export = await build_weekly_mission_board_export(
        limit=limit,
        website_dir=website_dir,
        hard_exclude_item_ids=hard_exclude,
        repo_recency_map=repo_recency,
        now=ref,
        window_start_utc=start_utc,
        window_end_utc=end_utc,
    )

    export_path = Path(config.SOCIAL_VIDEOS_DIR) / edition_id / "mission_board_export.json"
    await asyncio.to_thread(export_path.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(export_path.write_text, export.model_dump_json(indent=2), encoding="utf-8")

    featured_ids = [item.item_id for item in export.items]
    if featured_ids:
        target_platforms = list(dict.fromkeys(config.SOCIAL_VIDEO_PLATFORMS)) or ["linkedin"]
        edition = WeeklyVideoEdition(
            edition_id=edition_id,
            created_at=ref.isoformat(),
            series="mission_board",
            overall_status="data_ready",
            top5_export_path=str(export_path),
            featured_arxiv_ids=[],
            featured_item_ids=featured_ids,
            platforms={plat: PlatformPublishState(status="pending_render") for plat in target_platforms},
        )
    else:
        edition = WeeklyVideoEdition(
            edition_id=edition_id,
            created_at=ref.isoformat(),
            series="mission_board",
            overall_status="skipped",
            top5_export_path=str(export_path),
            featured_arxiv_ids=[],
            featured_item_ids=[],
            platforms={},
        )

    await social_editions_store.put_async(edition_id, edition)
    logger.info(
        f"Queued weekly Mission Board edition {edition_id} ({edition.overall_status}, {len(featured_ids)} issue(s))."
    )
    return edition
