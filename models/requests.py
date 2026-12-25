from pydantic import BaseModel, field_validator
from typing import Optional, Literal, Dict, Any
from models.library import AudienceTier, normalize_audience_tier

ThinkingLevel = Literal["minimal", "low", "medium", "high", "xhigh"]
ServiceTier = Literal["standard", "flex"]


class ContextBuildRequest(BaseModel):
    profile: Literal["full", "compact", "hybrid"]
    discord: str = "all"
    transcripts: str = "all"
    github: str = "all"
    github_mode: str = "both"
    since: Optional[str] = None
    max_tier: AudienceTier = "ec"
    shareable: bool = False
    intent: Literal["general", "agenda", "deep-analysis", "volunteer-onboarding", "partner-brief"] = "general"
    output_format: Literal["xml", "md", "both"] = "xml"
    dry_run: bool = False
    out: Optional[str] = None

    @field_validator("max_tier", mode="before")
    @classmethod
    def _coerce_max_tier(cls, v):
        return normalize_audience_tier(v)


class ConversationMessage(BaseModel):
    role: str
    content: str


class LLMRequest(BaseModel):
    task_type: Literal["strong", "fast"]
    prompt: str
    system: Optional[str] = None
    tools: Optional[list[Dict[str, Any]]] = None
    conversation: Optional[list[ConversationMessage]] = None
    multimodal_data: Optional[list[Dict[str, str]]] = None
    max_tokens: int = 8000
    response_schema: Optional[Dict[str, Any]] = None
    thinking_level: Optional[ThinkingLevel] = None
    timeout_seconds: Optional[float] = None
    model_override: Optional[str] = None
    service_tier: ServiceTier = "standard"
    usage_tag: Optional[str] = None
    entry_id: Optional[str] = None


class LLMUsageRecord(BaseModel):
    timestamp: str
    model: str
    thinking_level: Optional[str] = None
    service_tier: str = "standard"
    task_type: str = "strong"
    usage_tag: Optional[str] = None
    entry_id: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
