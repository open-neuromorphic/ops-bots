from datetime import datetime
import re
from typing import Literal, Optional
from pydantic import BaseModel, field_validator

AudienceTier = Literal["public", "volunteer", "onr_dev", "ec"]

TIER_ALIASES: dict[str, str] = {
    "core_leadership": "ec",
    "core-leadership": "ec",
    "clt": "ec",
}

TIER_RANKS: dict[str, int] = {
    "public": 0,
    "volunteer": 1,
    "onr_dev": 2,
    "ec": 3,
    "core_leadership": 3,
}

TIER_DISPLAY_LABELS: dict[str, str] = {
    "public": "Public",
    "volunteer": "Volunteer",
    "onr_dev": "ONR Dev",
    "ec": "Core Leadership Team",
    "core_leadership": "Core Leadership Team",
}

_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_FULL_DATE_RE = re.compile(r"^(\d{4})[-._/](\d{2})[-._/](\d{2})(?:[T\s].*)?$")
_YEAR_MONTH_RE = re.compile(r"^(\d{4})[-._/](\d{2})$")


def normalize_iso_date(raw: str) -> str:
    """Normalizes common date variants (YYYY-MM.DD, YYYY/MM/DD, YYYY-MM, ISO timestamps) to YYYY-MM-DD."""
    if not isinstance(raw, str):
        raise ValueError(f"Expected date string, got {type(raw).__name__}")
    cleaned = raw.strip()
    m_full = _FULL_DATE_RE.match(cleaned)
    if m_full:
        candidate = f"{m_full.group(1)}-{m_full.group(2)}-{m_full.group(3)}"
    else:
        m_ym = _YEAR_MONTH_RE.match(cleaned)
        if m_ym:
            candidate = f"{m_ym.group(1)}-{m_ym.group(2)}-01"
        else:
            raise ValueError(f"Invalid date format {raw!r}; expected YYYY-MM-DD")
    if not _ISO_DATE_RE.match(candidate):
        raise ValueError(f"Invalid ISO date {candidate!r}")
    datetime.strptime(candidate, "%Y-%m-%d")
    return candidate


def normalize_audience_tier(raw: str) -> str:
    """Maps governance tier aliases (e.g., core_leadership) to canonical storage tier keys."""
    if not isinstance(raw, str):
        return raw
    cleaned = raw.strip().lower()
    return TIER_ALIASES.get(cleaned, cleaned)


def tier_display_label(tier: str) -> str:
    cleaned = (tier or "").strip().lower()
    return TIER_DISPLAY_LABELS.get(cleaned, tier)


class LibraryEntry(BaseModel):
    id: str
    title: str
    date: str
    source_type: str
    category_tag: str
    tagged_by: str = "system"
    excluded: bool = False
    exclusion_reason: Optional[str] = None
    external_id: Optional[str] = None
    source_path: Optional[str] = None
    content_hash: Optional[str] = None
    token_count: Optional[int] = None
    summary_path: Optional[str] = None
    summary_source_hash: Optional[str] = None
    summary_date: Optional[str] = None
    summary_model: Optional[str] = None
    summary_model_id: Optional[str] = None
    summary_thinking_level: Optional[str] = None
    summary_service_tier: Optional[str] = None
    summary_prompt_version: Optional[str] = None
    summary_input_tokens: Optional[int] = None
    summary_output_tokens: Optional[int] = None
    summary_cost_usd: Optional[float] = None
    summary_history_count: int = 0
    audience_tier: AudienceTier = "ec"
    confidentiality_note: Optional[str] = None

    @field_validator("date", mode="before")
    @classmethod
    def _validate_date(cls, v):
        return normalize_iso_date(v)

    @field_validator("audience_tier", mode="before")
    @classmethod
    def _validate_tier(cls, v):
        return normalize_audience_tier(v)
