from pathlib import Path
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field

PlatformStatus = Literal[
    "pending_render",
    "rendered",
    "pending_approval",
    "published",
    "rejected",
    "failed",
]

EditionStatus = Literal[
    "data_ready",
    "rendered",
    "pending_approval",
    "published",
    "skipped",
    "failed",
]


class PlatformPublishState(BaseModel):
    status: PlatformStatus = "pending_render"
    rendered_mp4_path: Optional[str] = None
    stills_dir: Optional[str] = None
    caption_text: Optional[str] = None
    review_message_id: Optional[int] = None
    review_thread_id: Optional[int] = None
    review_starter_message_id: Optional[int] = None
    external_asset_urn: Optional[str] = None
    external_post_url: Optional[str] = None
    error_message: Optional[str] = None
    rendered_at: Optional[str] = None
    published_at: Optional[str] = None


class WeeklyVideoEdition(BaseModel):
    edition_id: str
    created_at: str
    overall_status: EditionStatus = "data_ready"
    top5_export_path: str
    featured_arxiv_ids: List[str] = Field(default_factory=list)
    platforms: Dict[str, PlatformPublishState] = Field(default_factory=dict)


class VideoRenderResult(BaseModel):
    out_mp4: Path
    stills_dir: Optional[Path] = None
    duration_seconds: float
    slide_names: List[str]
    file_size_bytes: int
    audio_track: Optional[str] = None


def compute_overall_status(platforms: Dict[str, PlatformPublishState]) -> EditionStatus:
    """Derives an edition's aggregate lifecycle status across all configured platforms."""
    if not platforms:
        return "skipped"
    statuses = [p.status for p in platforms.values()]
    if "pending_render" in statuses:
        return "data_ready"
    if all(s == "published" for s in statuses):
        return "published"
    if all(s == "rejected" for s in statuses):
        return "skipped"
    if "pending_approval" in statuses:
        return "pending_approval"
    if "rendered" in statuses:
        return "rendered"
    if "failed" in statuses:
        return "failed"
    if "published" in statuses:
        return "published"
    return "skipped"
