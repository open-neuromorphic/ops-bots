from pydantic import BaseModel
from typing import Optional, Literal, Dict, Any
from models.library import AudienceTier

ThinkingLevel = Literal["minimal", "low", "medium", "high", "xhigh"]


class ContextBuildRequest(BaseModel):
    profile: Literal["full", "compact", "hybrid"]
    discord: str = "all"
    transcripts: str = "all"
    github: str = "all"
    github_mode: str = "both"
    since: Optional[str] = None
    max_tier: AudienceTier = "ec"
    dry_run: bool = False
    out: Optional[str] = None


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
