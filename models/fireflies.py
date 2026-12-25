from pydantic import BaseModel, Field, field_validator
from typing import Optional, List
from models.library import AudienceTier, normalize_audience_tier


class FirefliesQuota(BaseModel):
    user_id: Optional[str] = None
    email: Optional[str] = None
    name: Optional[str] = None
    minutes_consumed: float = 0.0
    num_transcripts: int = 0


class FirefliesPendingItem(BaseModel):
    recording_id: str
    title: str
    date: str
    duration_minutes: float = 0.0
    summary_status: Optional[str] = None
    silent_meeting: Optional[bool] = None
    fred_joined: Optional[bool] = None
    transcript_url: Optional[str] = None
    first_seen_at: str
    last_checked_at: str


class FirefliesPendingRegistry(BaseModel):
    items: dict[str, FirefliesPendingItem] = Field(default_factory=dict)


class FirefliesAlertState(BaseModel):
    last_quota_alert_at: Optional[str] = None
    last_quota_minutes: float = 0.0
    alerted_pending_ids: List[str] = Field(default_factory=list)


class FirefliesOverride(BaseModel):
    source_type: Optional[str] = None
    category_tag: Optional[str] = None
    audience_tier: Optional[AudienceTier] = None
    excluded: Optional[bool] = None

    @field_validator("audience_tier", mode="before")
    @classmethod
    def _coerce_audience_tier(cls, v):
        if v is None:
            return None
        return normalize_audience_tier(v)


class FirefliesPruneCandidate(BaseModel):
    recording_id: str
    title: str
    date: str
    duration_minutes: float = 0.0
    audience_tier: AudienceTier = "ec"
    raw_path: str
    formatted_path: str


class FirefliesSyncResult(BaseModel):
    quota: Optional[FirefliesQuota] = None
    total_remote: int = 0
    already_verified: int = 0
    newly_archived: int = 0
    rescued_from_pending: int = 0
    pending_untranscribed: List[FirefliesPendingItem] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)


class FirefliesPruneResult(BaseModel):
    requested: int = 0
    deleted_ids: List[str] = Field(default_factory=list)
    skipped: List[str] = Field(default_factory=list)
    failed: List[str] = Field(default_factory=list)
    freed_minutes: float = 0.0
