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
