from pydantic import BaseModel
from typing import Optional, Literal

AudienceTier = Literal["public", "volunteer", "onr_dev", "ec"]

TIER_RANKS: dict[str, int] = {
    "public": 0,
    "volunteer": 1,
    "onr_dev": 2,
    "ec": 3,
}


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
