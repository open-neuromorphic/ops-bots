import asyncio
from email.utils import parsedate_to_datetime
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import config
from models.fireflies import (
    FirefliesAlertState,
    FirefliesOverride,
    FirefliesPendingItem,
    FirefliesPendingRegistry,
    FirefliesPruneCandidate,
    FirefliesPruneResult,
    FirefliesQuota,
    FirefliesSyncResult,
)
from models.library import AudienceTier
from models.meta import atomic_write_json, atomic_write_text
from services.cache import hash_of
from services.http import get_session
from services.state_store import TypedStateStore
from context_engine.library_index import ContextLibrary

logger = logging.getLogger(__name__)

MAX_GRAPHQL_RETRIES = 3
MAX_RETRY_SLEEP_SECONDS = 90.0


class FirefliesRateLimitError(RuntimeError):
    """Raised when Fireflies rate limits exceed bounded retry/sleep limits."""


def _parse_retry_after(raw: str | None, default: float = 60.0) -> float:
    if not raw:
        return default
    cleaned = raw.strip()
    try:
        return max(1.0, float(cleaned))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(1.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return default


pending_store = TypedStateStore(FirefliesPendingRegistry, "fireflies")
alert_store = TypedStateStore(FirefliesAlertState, "fireflies")

USER_QUOTA_QUERY = """
query GetUserQuota {
  user {
    user_id
    email
    name
    num_transcripts
    minutes_consumed
  }
}
"""

LIST_TRANSCRIPTS_QUERY = """
query ListTranscripts($limit: Int, $skip: Int) {
  transcripts(limit: $limit, skip: $skip) {
    id
    title
    dateString
    duration
    host_email
    organizer_email
    transcript_url
    meeting_info {
      fred_joined
      silent_meeting
      summary_status
    }
  }
}
"""

GET_TRANSCRIPT_QUERY = """
query GetTranscript($transcriptId: String!) {
  transcript(id: $transcriptId) {
    id
    title
    dateString
    date
    duration
    transcript_url
    meeting_link
    calendar_id
    host_email
    organizer_email
    fireflies_users
    participants
    meeting_info {
      fred_joined
      silent_meeting
      summary_status
    }
    meeting_attendees {
      displayName
      email
      name
      location
    }
    speakers {
      id
      name
    }
    sentences {
      index
      speaker_name
      speaker_id
      text
      raw_text
      start_time
      end_time
    }
    summary {
      overview
      short_summary
      short_overview
      gist
      bullet_gist
      shorthand_bullet
      action_items
      outline
      keywords
      meeting_type
      topics_discussed
      transcript_chapters
    }
  }
}
"""

DELETE_TRANSCRIPT_MUTATION = """
mutation DeleteTranscript($id: String!) {
  deleteTranscript(id: $id) {
    id
    title
    dateString
    duration
  }
}
"""


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "_", name).strip()
    return cleaned[:80] or "untitled"


def format_timestamp(value) -> str:
    try:
        total_seconds = int(float(value))
        mins, secs = divmod(total_seconds, 60)
        hours, mins = divmod(mins, 60)
        return f"{hours:02d}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"
    except (TypeError, ValueError):
        return str(value or "00:00")


def sentence_char_count(transcript: dict) -> int:
    sentences = transcript.get("sentences") or []
    return sum(len((s.get("text") or "").strip()) for s in sentences if isinstance(s, dict))


def has_verified_sentences(transcript: dict, min_chars: int | None = None) -> bool:
    threshold = config.FIREFLIES_MIN_CHARS if min_chars is None else min_chars
    return sentence_char_count(transcript) >= threshold


def find_formatted_file(recording_id: str) -> Optional[Path]:
    fmt_dir = Path(config.FIREFLIES_FMT_DIR)
    if not fmt_dir.exists():
        return None
    matches = sorted(fmt_dir.glob(f"*_{recording_id}.txt"))
    return matches[0] if matches else None


def is_verified_archived(raw_path: Path, fmt_path: Optional[Path], expected_id: str) -> bool:
    if not raw_path.exists() or raw_path.stat().st_size == 0:
        return False
    if not fmt_path or not fmt_path.exists() or fmt_path.stat().st_size == 0:
        return False
    try:
        data = json.loads(raw_path.read_text(encoding="utf-8"))
        return data.get("id") == expected_id and has_verified_sentences(data)
    except Exception:
        return False


def format_transcript_text(t: dict, source_type: str, category_tag: str, audience_tier: str) -> str:
    title = t.get("title") or "Untitled Meeting"
    date_str = t.get("dateString") or "Unknown date"
    duration = t.get("duration")
    participants = t.get("participants") or []
    summary = t.get("summary") or {}
    sentences = t.get("sentences") or []

    lines = [
        "--- MEETING METADATA ---",
        f"Title: {title}",
        f"Date: {date_str}",
        f"Duration (min): {duration}",
        f"Recording ID: {t.get('id')}",
        f"Classification: {source_type} | category={category_tag} | tier={audience_tier}",
        f"Host: {t.get('host_email') or 'N/A'}",
        f"Participants: {', '.join(participants) if participants else 'N/A'}",
        f"Fireflies URL: {t.get('transcript_url') or 'N/A'}",
        "--------------------------",
        "",
    ]

    overview = summary.get("overview") or summary.get("short_summary") or summary.get("gist")
    if overview:
        lines += ["## Summary", str(overview).strip(), ""]
    if summary.get("action_items"):
        lines += ["## Action Items", str(summary["action_items"]).strip(), ""]
    if summary.get("keywords"):
        kw = summary["keywords"]
        lines += ["## Keywords", ", ".join(kw) if isinstance(kw, list) else str(kw), ""]

    lines += ["## Transcript", ""]

    current_speaker = None
    first_ts = "00:00"
    accumulated: list[str] = []
    for s in sentences:
        text = (s.get("text") or "").strip()
        if not text:
            continue
        speaker = s.get("speaker_name") or f"Speaker {s.get('speaker_id', '?')}"
        ts = format_timestamp(s.get("start_time"))
        if speaker != current_speaker:
            if current_speaker and accumulated:
                lines.append(f"[{first_ts}] {current_speaker}: {' '.join(accumulated)}\n")
            current_speaker = speaker
            first_ts = ts
            accumulated = [text]
        else:
            accumulated.append(text)
    if current_speaker and accumulated:
        lines.append(f"[{first_ts}] {current_speaker}: {' '.join(accumulated)}\n")

    return "\n".join(lines)


def load_fireflies_overrides() -> dict[str, FirefliesOverride]:
    path = Path(config.META_DIR) / "fireflies_overrides.json"
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {k: FirefliesOverride.model_validate(v) for k, v in raw.items()}
    except Exception as e:
        logger.warning(f"Failed to load fireflies_overrides.json: {e}")
        return {}


def classify_fireflies_meeting(
    title: str,
    recording_id: str | None = None,
    overrides: dict[str, FirefliesOverride] | None = None,
) -> tuple[str, str, AudienceTier, str]:
    if overrides and recording_id and recording_id in overrides:
        ov = overrides[recording_id]
        return (
            ov.source_type or "meeting_transcript",
            ov.category_tag or "uncategorized",
            ov.audience_tier or "ec",
            "fireflies:manual_override",
        )

    clean_title = (title or "").strip()
    for rule in config.FIREFLIES_CLASSIFICATION_RULES:
        pattern = rule.get("pattern")
        if not pattern:
            continue
        if re.search(pattern, clean_title):
            tier: AudienceTier = rule.get("audience_tier", "ec")
            return (
                rule.get("source_type", "meeting_transcript"),
                rule.get("category_tag", "uncategorized"),
                tier,
                "fireflies:rule",
            )

    return "meeting_transcript", "uncategorized", "ec", "fireflies:auto_default_ec"


def formatted_path_for(transcript: dict) -> Path:
    tid = transcript["id"]
    date_prefix = (transcript.get("dateString") or "unknown-date")[:10]
    safe_title = sanitize_filename(transcript.get("title") or "Untitled")
    return Path(config.FIREFLIES_FMT_DIR) / f"{date_prefix}_{safe_title}_{tid}.txt"


async def _graphql_request(
    query: str,
    variables: dict | None = None,
    max_retries: int = MAX_GRAPHQL_RETRIES,
    max_sleep_seconds: float = MAX_RETRY_SLEEP_SECONDS,
) -> dict:
    api_key = config.FIREFLIES_API_KEY
    if not api_key:
        raise ValueError("FIREFLIES_API_KEY is not configured in secrets/.env.")

    session = await get_session()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    for attempt in range(max_retries + 1):
        async with session.post(
            config.FIREFLIES_API_URL,
            json={"query": query, "variables": variables or {}},
            headers=headers,
            timeout=60,
        ) as resp:
            if resp.status == 429:
                wait_seconds = _parse_retry_after(resp.headers.get("Retry-After"), default=60.0) + 1.0
                if wait_seconds > max_sleep_seconds or attempt >= max_retries:
                    raise FirefliesRateLimitError(
                        f"Fireflies HTTP 429 rate limit exceeded (retry after ~{wait_seconds:.0f}s)."
                    )
                logger.warning(f"Fireflies 429 rate limit. Sleeping {wait_seconds:.1f}s (attempt {attempt + 1}/{max_retries})...")
                await asyncio.sleep(wait_seconds)
                continue

            resp.raise_for_status()
            payload = await resp.json()

            if "errors" in payload:
                first_err = payload["errors"][0]
                code = (first_err.get("extensions") or {}).get("code")
                if code == "too_many_requests":
                    retry_ms = ((first_err.get("extensions") or {}).get("metadata") or {}).get("retryAfter")
                    wait_seconds = 60.0
                    if retry_ms:
                        try:
                            wait_seconds = max(1.0, (float(retry_ms) / 1000.0) - time.time() + 1.0)
                        except (TypeError, ValueError):
                            wait_seconds = 60.0
                    if wait_seconds > max_sleep_seconds or attempt >= max_retries:
                        raise FirefliesRateLimitError(
                            f"Fireflies GraphQL too_many_requests (retry after ~{wait_seconds:.0f}s); aborting to prevent sync deadlock."
                        )
                    logger.warning(
                        f"Fireflies GraphQL too_many_requests. Sleeping {wait_seconds:.1f}s (attempt {attempt + 1}/{max_retries})..."
                    )
                    await asyncio.sleep(wait_seconds)
                    continue
                raise RuntimeError(json.dumps(payload["errors"]))

            remaining = resp.headers.get("X-RateLimit-Remaining")
            if remaining is not None:
                try:
                    if int(remaining) <= 1:
                        reset_in = _parse_retry_after(resp.headers.get("X-RateLimit-Reset"), default=5.0)
                        await asyncio.sleep(min(reset_in + 1.0, min(65.0, max_sleep_seconds)))
                except ValueError:
                    pass

            return payload["data"]

    raise FirefliesRateLimitError("Fireflies rate limit retries exhausted.")


async def fetch_quota() -> FirefliesQuota:
    data = await _graphql_request(USER_QUOTA_QUERY)
    user = data.get("user") or {}
    return FirefliesQuota(
        user_id=user.get("user_id"),
        email=user.get("email"),
        name=user.get("name"),
        minutes_consumed=float(user.get("minutes_consumed") or 0.0),
        num_transcripts=int(user.get("num_transcripts") or 0),
    )


async def fetch_all_meeting_stubs() -> list[dict]:
    stubs = []
    limit = 50
    skip = 0
    while True:
        data = await _graphql_request(LIST_TRANSCRIPTS_QUERY, {"limit": limit, "skip": skip})
        batch = data.get("transcripts") or []
        stubs.extend(batch)
        if len(batch) < limit:
            break
        skip += limit
    return stubs


async def sync_fireflies() -> FirefliesSyncResult:
    result = FirefliesSyncResult()
    raw_dir = Path(config.FIREFLIES_RAW_DIR)
    fmt_dir = Path(config.FIREFLIES_FMT_DIR)
    blanks_dir = Path(config.FIREFLIES_BLANKS_DIR)
    raw_dir.mkdir(parents=True, exist_ok=True)
    fmt_dir.mkdir(parents=True, exist_ok=True)
    blanks_dir.mkdir(parents=True, exist_ok=True)

    result.quota = await fetch_quota()
    stubs = await fetch_all_meeting_stubs()
    result.total_remote = len(stubs)

    pending_reg = await pending_store.get_async("pending_transcription") or FirefliesPendingRegistry()
    remote_ids = {s["id"] for s in stubs}
    for stale_id in list(pending_reg.items):
        if stale_id not in remote_ids:
            pending_reg.items.pop(stale_id, None)
            stale_blank = blanks_dir / f"{stale_id}.json"
            if stale_blank.exists():
                stale_blank.unlink()

    overrides = load_fireflies_overrides()
    now_iso = datetime.now(timezone.utc).isoformat()

    for stub in stubs:
        tid = stub["id"]
        raw_path = raw_dir / f"{tid}.json"
        existing_fmt = find_formatted_file(tid)

        if await asyncio.to_thread(is_verified_archived, raw_path, existing_fmt, tid):
            result.already_verified += 1
            pending_reg.items.pop(tid, None)
            continue

        try:
            data = await _graphql_request(GET_TRANSCRIPT_QUERY, {"transcriptId": tid})
            transcript = data.get("transcript")
        except Exception as e:
            msg = f"Failed to fetch Fireflies transcript {tid}: {e}"
            logger.error(msg)
            result.errors.append(msg)
            if isinstance(e, FirefliesRateLimitError):
                break
            continue

        if not transcript:
            continue

        meeting_info = transcript.get("meeting_info") or stub.get("meeting_info") or {}
        if not has_verified_sentences(transcript):
            stub_json = blanks_dir / f"{tid}.json"
            await asyncio.to_thread(atomic_write_json, stub_json, transcript)

            prev = pending_reg.items.get(tid)
            pending_item = FirefliesPendingItem(
                recording_id=tid,
                title=transcript.get("title") or stub.get("title") or "Untitled",
                date=(transcript.get("dateString") or stub.get("dateString") or "")[:10],
                duration_minutes=float(transcript.get("duration") or stub.get("duration") or 0.0),
                summary_status=meeting_info.get("summary_status"),
                silent_meeting=meeting_info.get("silent_meeting"),
                fred_joined=meeting_info.get("fred_joined"),
                transcript_url=transcript.get("transcript_url") or stub.get("transcript_url"),
                first_seen_at=prev.first_seen_at if prev else now_iso,
                last_checked_at=now_iso,
            )
            pending_reg.items[tid] = pending_item
            await asyncio.sleep(1.2)
            continue

        source_type, category_tag, audience_tier, _ = classify_fireflies_meeting(
            transcript.get("title") or "", tid, overrides
        )
        fmt_path = formatted_path_for(transcript)
        await asyncio.to_thread(atomic_write_json, raw_path, transcript)
        await asyncio.to_thread(
            atomic_write_text,
            fmt_path,
            format_transcript_text(transcript, source_type, category_tag, audience_tier),
        )

        blank_stub = blanks_dir / f"{tid}.json"
        if blank_stub.exists():
            blank_stub.unlink()
        if tid in pending_reg.items:
            pending_reg.items.pop(tid)
            result.rescued_from_pending += 1
        else:
            result.newly_archived += 1

        await asyncio.sleep(1.2)

    await pending_store.put_async("pending_transcription", pending_reg)
    result.pending_untranscribed = sorted(pending_reg.items.values(), key=lambda x: x.date, reverse=True)
    return result


async def list_prune_candidates(
    lib: ContextLibrary | None = None,
    before_date: str | None = None,
    limit: int | None = None,
) -> list[FirefliesPruneCandidate]:
    lib = lib or ContextLibrary()
    stubs = await fetch_all_meeting_stubs()
    overrides = load_fireflies_overrides()
    raw_dir = Path(config.FIREFLIES_RAW_DIR)

    candidates: list[FirefliesPruneCandidate] = []
    for stub in stubs:
        tid = stub["id"]
        date_str = (stub.get("dateString") or "")[:10]
        if before_date and (not date_str or date_str >= before_date):
            continue

        raw_path = raw_dir / f"{tid}.json"
        fmt_path = find_formatted_file(tid)
        if not is_verified_archived(raw_path, fmt_path, tid):
            continue

        entry = lib.get(f"fireflies:{tid}")
        if not entry or entry.content_hash != hash_of(fmt_path):
            continue

        _, _, tier, _ = classify_fireflies_meeting(stub.get("title") or "", tid, overrides)
        candidates.append(
            FirefliesPruneCandidate(
                recording_id=tid,
                title=stub.get("title") or entry.title,
                date=date_str or entry.date,
                duration_minutes=float(stub.get("duration") or 0.0),
                audience_tier=entry.audience_tier or tier,
                raw_path=str(raw_path),
                formatted_path=str(fmt_path),
            )
        )

    candidates.sort(key=lambda c: (c.date, c.recording_id))
    return candidates[:limit] if limit else candidates


async def prune_recordings(
    recording_ids: list[str],
    lib: ContextLibrary | None = None,
) -> FirefliesPruneResult:
    lib = lib or ContextLibrary()
    raw_dir = Path(config.FIREFLIES_RAW_DIR)
    log_dir = Path(config.STATE_DIR) / "fireflies"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "deleted_log.jsonl"

    result = FirefliesPruneResult(requested=len(recording_ids))

    for tid in recording_ids:
        raw_path = raw_dir / f"{tid}.json"
        fmt_path = find_formatted_file(tid)
        if not is_verified_archived(raw_path, fmt_path, tid):
            result.skipped.append(f"{tid} (not verified archived with meaningful sentences)")
            continue

        entry = lib.get(f"fireflies:{tid}")
        if not entry or entry.content_hash != hash_of(fmt_path):
            result.skipped.append(f"{tid} (not indexed in library.json with current hash)")
            continue

        try:
            data = await _graphql_request(DELETE_TRANSCRIPT_MUTATION, {"id": tid})
            deleted_meta = data.get("deleteTranscript") or {"id": tid}
            dur = float(deleted_meta.get("duration") or 0.0)
            result.deleted_ids.append(tid)
            result.freed_minutes += dur

            record = {
                "deleted_at_utc": datetime.now(timezone.utc).isoformat(),
                "result": deleted_meta,
            }
            with log_path.open("a", encoding="utf-8") as lf:
                lf.write(json.dumps(record) + "\n")
        except Exception as e:
            result.failed.append(f"{tid}: {e}")
            if isinstance(e, FirefliesRateLimitError):
                break

        await asyncio.sleep(6.5)

    return result
