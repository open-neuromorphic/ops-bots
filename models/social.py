from pathlib import Path
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field

VideoSeries = Literal["research", "mission_board"]

MissionBoardPriorityTier = Literal[
    "good_first_and_help_wanted",
    "good_first_issue",
    "help_wanted",
    "new_issue",
    "community_open",
]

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


class MissionBoardWindow(BaseModel):
    days: int = 7
    start_utc: str
    end_utc: str


class MissionBoardIssueItem(BaseModel):
    rank: int = 0
    item_id: str
    project_name: str
    project_slug: Optional[str] = None
    project_description: str = ""
    project_url: Optional[str] = None
    repo: str
    repo_language: Optional[str] = None
    is_collab_network: bool = False
    is_mission_board: bool = True
    number: int
    title: str
    summary: str = ""
    url: str
    labels: List[str] = Field(default_factory=list)
    display_tags: List[str] = Field(default_factory=list)
    has_good_first_issue: bool = False
    has_help_wanted: bool = False
    is_new: bool = False
    created_at: str
    updated_at: str
    comments_count: int = 0
    assignee_count: int = 0
    priority_tier: MissionBoardPriorityTier = "community_open"
    priority_badge: str = "Open Issue"
    score: float = 0.0
    selection_reason: str = ""


class WeeklyMissionBoardExport(BaseModel):
    series: Literal["mission_board"] = "mission_board"
    note: str = ""
    generated_at: str
    window: MissionBoardWindow
    mission_board_url: str = (
        "https://open-neuromorphic.org/getting-involved/solving-neuromorphic-computings-key-challenges/"
    )
    total_projects_scanned: int = 0
    total_candidates_evaluated: int = 0
    limit: int = 5
    items: List[MissionBoardIssueItem] = Field(default_factory=list)


class WeeklyVideoEdition(BaseModel):
    edition_id: str
    created_at: str
    series: VideoSeries = "research"
    overall_status: EditionStatus = "data_ready"
    top5_export_path: str
    featured_arxiv_ids: List[str] = Field(default_factory=list)
    featured_item_ids: List[str] = Field(default_factory=list)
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
