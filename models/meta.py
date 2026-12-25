import json
import logging
import os
import re
import tempfile
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger(__name__)

ThreadStatus = Literal["active", "resolved", "archived", "paused"]
VALID_THREAD_STATUSES: tuple[str, ...] = ("active", "resolved", "archived", "paused")

_STATUS_ALIASES: dict[str, ThreadStatus] = {
    "active": "active",
    "in_progress": "active",
    "in-progress": "active",
    "ongoing": "active",
    "resolved": "resolved",
    "completed": "resolved",
    "done": "resolved",
    "closed": "resolved",
    "archived": "archived",
    "paused": "paused",
    "on_hold": "paused",
    "on-hold": "paused",
    "blocked": "paused",
}


class MetaLoadError(RuntimeError):
    """Raised in strict mode when an existing meta JSON file fails parsing or validation."""


def normalize_thread_status(raw_status: Any) -> ThreadStatus:
    """Normalizes supported status aliases or raises ValueError for invalid values."""
    if not isinstance(raw_status, str) or not raw_status.strip():
        raise ValueError(f"Empty thread status; expected one of {VALID_THREAD_STATUSES}.")
    normalized = _STATUS_ALIASES.get(raw_status.strip().lower())
    if normalized is None:
        raise ValueError(f"Invalid thread status {raw_status!r}; expected one of {VALID_THREAD_STATUSES}.")
    return normalized


class ThreadHistoryNote(BaseModel):
    model_config = ConfigDict(extra="allow")

    date: str
    note: str
    source_entry: str = ""


class ThreadEntry(BaseModel):
    model_config = ConfigDict(validate_assignment=True, extra="allow")

    title: str
    category: str = "other"
    status: ThreadStatus = "active"
    summary: str = ""
    history: List[ThreadHistoryNote] = Field(default_factory=list)
    last_updated: str = ""
    last_updated_by_run: str = ""
    related_entities: List[str] = Field(default_factory=list)
    confidentiality_note: Optional[str] = None

    @field_validator("status", mode="before")
    @classmethod
    def _coerce_status(cls, v: Any) -> ThreadStatus:
        return normalize_thread_status(v)


class VerificationStatus(str, Enum):
    UNVERIFIED = "unverified"
    PENDING_CHALLENGE = "pending_challenge"
    VERIFIED = "verified"


class EntityEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    canonical_name: str = ""
    website_slug: Optional[str] = None
    discord_handles: List[str] = Field(default_factory=list)
    fathom_names: List[str] = Field(default_factory=list)
    github_username: Optional[str] = None
    transcript_aliases: List[str] = Field(default_factory=list)
    role: Optional[str] = None
    notes: Optional[str] = None
    misheard_as: List[str] = Field(default_factory=list)
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    verification_token: Optional[str] = None
    social_links: Dict[str, str] = Field(default_factory=dict)
    pending_social_links: Dict[str, str] = Field(default_factory=dict)


class LibrarySyncState(BaseModel):
    last_full_sync_at: Optional[str] = None
    last_discord_sync_at: Optional[str] = None
    last_fireflies_sync_at: Optional[str] = None
    last_github_sync_at: Optional[str] = None
    last_sync_summary: Optional[str] = None
    discord_months_refreshed: int = 0
    fireflies_newly_archived: int = 0
    github_updated: int = 0
    library_updated: int = 0


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically writes UTF-8 text via a same-directory temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))


def _strip_trailing_commas(raw: str) -> str:
    return re.sub(r",\s*([\]}])", r"\1", raw)


def load_threads_ledger(path: Path, strict: bool = False) -> Dict[str, ThreadEntry]:
    """Loads and validates threads_ledger.json. Raises MetaLoadError on failure when strict=True."""
    if not path.exists():
        return {}
    try:
        raw_data = json.loads(_strip_trailing_commas(path.read_text(encoding="utf-8")))
        if not isinstance(raw_data, dict):
            raise ValueError("threads_ledger.json root must be a JSON object")
        return {k: ThreadEntry.model_validate(v) for k, v in raw_data.items()}
    except Exception as e:
        if strict:
            raise MetaLoadError(f"Error loading threads ledger from {path}: {e}") from e
        logger.error(f"Error loading threads ledger from {path}: {e}")
        return {}


def save_threads_ledger(path: Path, ledger: Dict[str, ThreadEntry]) -> None:
    atomic_write_json(path, {k: v.model_dump(exclude_none=True) for k, v in ledger.items()})


def load_entity_glossary(path: Path, strict: bool = False) -> Dict[str, Any]:
    """Loads entity_glossary.json. Raises MetaLoadError on failure when strict=True."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(_strip_trailing_commas(path.read_text(encoding="utf-8")))
        if not isinstance(raw, dict):
            raise ValueError("entity_glossary.json root must be a JSON object")
        res: Dict[str, Any] = {}
        for k, v in raw.items():
            if k == "known_non_persons" or not isinstance(v, dict):
                res[k] = v
            else:
                res[k] = EntityEntry.model_validate(v)
        return res
    except Exception as e:
        if strict:
            raise MetaLoadError(f"Error loading entity glossary from {path}: {e}") from e
        logger.error(f"Error loading entity glossary from {path}: {e}")
        return {}


def save_entity_glossary(path: Path, glossary: Dict[str, Any]) -> None:
    out_data: Dict[str, Any] = {}
    for k, v in glossary.items():
        if k == "known_non_persons" or not isinstance(v, EntityEntry):
            out_data[k] = v
        else:
            dumped = v.model_dump(exclude_none=True)
            if not dumped.get("pending_social_links"):
                dumped.pop("pending_social_links", None)
            out_data[k] = dumped
    atomic_write_json(path, out_data)


def load_review_queue(queue_path: Path, strict: bool = False) -> List[Dict[str, Any]]:
    """Loads meta/pending_review.json. Raises MetaLoadError on corruption when strict=True."""
    if not queue_path.exists():
        return []
    try:
        raw = queue_path.read_text(encoding="utf-8").strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            raise ValueError("pending_review.json root must be a JSON array")
        return parsed
    except Exception as e:
        if strict:
            raise MetaLoadError(f"Error loading review queue from {queue_path}: {e}") from e
        logger.error(f"Error loading review queue from {queue_path}: {e}")
        return []


def save_review_queue(queue_path: Path, queue: List[Dict[str, Any]]) -> None:
    if not queue:
        if queue_path.exists():
            queue_path.unlink()
    else:
        atomic_write_json(queue_path, queue)


def append_review_proposals(queue_path: Path, proposals: List[Dict[str, Any]]) -> int:
    """Appends deduplicated proposals atomically; refuses to overwrite corrupt queues."""
    if not proposals:
        return 0
    queue = load_review_queue(queue_path, strict=True)
    seen = {
        (str(item.get("thread_id") or ""), str(item.get("source_run") or ""), str(item.get("date") or ""))
        for item in queue
        if isinstance(item, dict)
    }
    added = 0
    for proposal in proposals:
        key = (
            str(proposal.get("thread_id") or ""),
            str(proposal.get("source_run") or ""),
            str(proposal.get("date") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        queue.append(proposal)
        added += 1
    if added:
        save_review_queue(queue_path, queue)
    return added


def apply_review_decision(
    meta_dir: Path,
    action: Literal["accept", "reject", "skip"],
) -> tuple[bool, str]:
    """Applies accept/reject/skip to the head of pending_review.json atomically and strictly."""
    queue_path = meta_dir / "pending_review.json"
    ledger_path = meta_dir / "threads_ledger.json"

    queue = load_review_queue(queue_path, strict=True)
    if not queue:
        return False, "ℹ️ Queue is already empty."

    item = queue[0]
    tid = str(item.get("thread_id") or "").strip()

    if action == "skip":
        queue.append(queue.pop(0))
        save_review_queue(queue_path, queue)
        return True, f"⏭️ Skipped proposal for `{tid}`."

    if action == "reject":
        queue.pop(0)
        save_review_queue(queue_path, queue)
        return True, f"❌ Rejected proposal for `{tid}`."

    if action == "accept":
        if not tid:
            raise ValueError("Queued proposal is missing `thread_id`.")

        ledger = load_threads_ledger(ledger_path, strict=True)
        raw_status = item.get("status")
        validated_status = normalize_thread_status(raw_status) if raw_status else None

        if tid not in ledger:
            ledger[tid] = ThreadEntry(
                title=f"New Thread: {tid}",
                category="other",
                status=validated_status or "active",
                summary="AI proposed thread. Needs human summary.",
                last_updated=str(item.get("date") or ""),
                last_updated_by_run=str(item.get("source_run") or ""),
            )
        entry = ledger[tid]
        if validated_status is not None:
            entry.status = validated_status
        if item.get("date"):
            entry.last_updated = str(item["date"])
        if item.get("source_run"):
            entry.last_updated_by_run = str(item["source_run"])

        entry.history.append(
            ThreadHistoryNote(
                date=str(item.get("date") or ""),
                note=str(item.get("history_note") or ""),
                source_entry=str(item.get("source_run") or ""),
            )
        )
        # Write ledger before popping queue so a crash mid-save never drops an accepted item.
        save_threads_ledger(ledger_path, ledger)
        queue.pop(0)
        save_review_queue(queue_path, queue)
        return True, f"✅ Accepted `{tid}` into `threads_ledger.json`."

    raise ValueError(f"Unsupported review action: {action!r}")
