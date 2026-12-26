import os
import json
from pathlib import Path
from typing import Literal
from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent
SECRETS_DIR = PROJECT_ROOT / "secrets"
CONFIG_FILE = PROJECT_ROOT / "bot_config.json"

bot_config_data = {}
if CONFIG_FILE.exists():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            bot_config_data = json.load(f)
    except Exception as e:
        print(f"Warning: Failed to parse bot_config.json: {e}")


def get_conf(keys_path: str, default):
    keys = keys_path.split('.')
    val = bot_config_data
    for k in keys:
        if isinstance(val, dict) and k in val:
            val = val[k]
        else:
            return default
    return val


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(SECRETS_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore"
    )

    FATHOM_API_KEY: str | None = None
    FIREFLIES_API_KEY: str | None = None
    LIBRARY_BASE_DIR: str = "~/Documents/onm-library"

    LLM_STRONG_MODEL: str = "gemini-4-hydrogen"
    LLM_STRONG_FALLBACK_MODEL: str = "gemini-3.8-flash"
    LLM_EXTRA_FALLBACK_MODELS: str = "gemini-3.6-flash,gemini-3.5-flash-lite"
    LLM_FAST_MODEL: str = "gemini-3.5-flash-lite"
    LLM_STRONG_THINKING_LEVEL: str = "xhigh"
    LLM_FAST_THINKING_LEVEL: str = "minimal"
    GEMINI_API_KEY: str | None = None
    LLAMA_CPP_ENDPOINT: str | None = None

    LLAMA_SERVER_BIN: str = "~/Projects/llama.cpp/build/bin/llama-server"
    LLAMA_MODEL_PATH: str = "~/Projects/gemma-4-E4B_q4_0-it.gguf"

    GITHUB_TOKEN: str | None = None
    GITHUB_TOKEN_BOT: str | None = None

    PROD_REPO_OWNER: str = get_conf("github.prod_owner", "your-org")
    PROD_REPO_NAME: str = get_conf("github.prod_repo", "your-repo.github.io")
    STAGING_REPO_OWNER: str = get_conf("github.staging_owner", "your-bot-account")
    STAGING_REPO_NAME: str = get_conf("github.staging_repo", "your-repo.github.io")

    ONR_STAGING_REPO_OWNER: str = get_conf("github.onr_staging_owner", "your-org")
    ONR_STAGING_REPO_NAME: str = get_conf("github.onr_staging_repo", "onr-bot")

    DISCORD_GUILD_ID: int = get_conf("discord.guild_id", 0)

    EC_ADMIN_ROLE_IDS: str = ""
    CORE_LEADERSHIP_ROLE_IDS: str = ""
    CONTEXT_ENGINE_ALLOWED_ROLE_IDS: str = ""
    ONR_DEV_ROLE_IDS: str = ""
    VOLUNTEER_TECHNICAL_ROLE_IDS: str = ""
    VOLUNTEER_CONTENT_ROLE_IDS: str = ""

    DOCUMENT_ID: str | None = None
    LINKEDIN_ACCESS_TOKEN: str | None = None
    LINKEDIN_AUTHOR_URN: str | None = get_conf("social_publishing.linkedin_author_urn", None)
    BLUESKY_HANDLE: str | None = None
    BLUESKY_APP_PASSWORD: str | None = None
    BLUESKY_SERVICE_URL: str = "https://bsky.social"


settings = Settings()

ONR_RESEARCH_CHANNEL: int | str = get_conf("onr_research.target_channel", "research")
ONR_DISCUSSION_CHANNEL: int | str | None = get_conf("onr_research.discussion_channel", None)
ONR_REVIEWERS_CHANNEL: int | str = get_conf("onr_research.reviewers_channel", "research-review")
ONR_GENERAL_CHANNEL: int | str | None = get_conf("onr_research.general_channel", "general")
ONR_POLL_TIME: str = get_conf("onr_research.poll_time", "13:00")
ONR_POLL_TIMEZONE: str = get_conf("onr_research.poll_timezone", "America/Los_Angeles")
ONR_DISCUSSION_HOURS: int = get_conf("onr_research.discussion_duration_hours", 24)
ONR_PROPOSAL_DAYS: int = get_conf("onr_research.proposal_expiration_days", 7)
ARXIV_CURRENT_QUERY: str = get_conf("onr_research.arxiv_query", 'all:neuromorphic')
ARXIV_CURRENT_FLAGS: str = get_conf("onr_research.arxiv_flags", "sortBy=submittedDate&sortOrder=descending")

MAX_LOGO_IMAGE_BYTES: int = get_conf("pr_automation.max_logo_bytes", 5000000)
ALLOWED_LOGO_CONTENT_TYPES: str = get_conf("pr_automation.allowed_logo_types", "image/png,image/jpeg,image/gif,image/webp")
IMAGE_FETCH_TIMEOUT_SECONDS: int = get_conf("pr_automation.image_fetch_timeout_seconds", 20)
ALLOWED_LOGO_CONTENT_TYPES_SET: set[str] = {t.strip() for t in ALLOWED_LOGO_CONTENT_TYPES.split(",") if t.strip()}

CREDENTIALS_FILE: str = str(SECRETS_DIR / "credentials.json")
DRIVE_SCOPES: list[str] = ["https://www.googleapis.com/auth/documents.readonly",
                           "https://www.googleapis.com/auth/drive.readonly"]
DRIVE_TOKEN_FILE: str = str(SECRETS_DIR / "token.json")

CALENDAR_SCOPES: list[str] = ["https://www.googleapis.com/auth/calendar.events"]
CALENDAR_TOKEN_FILE: str = str(SECRETS_DIR / "token_calendar.json")
CALENDAR_ID: str = get_conf("google.calendar_id", "primary")

YOUTUBE_SCOPES: list[str] = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]
YOUTUBE_TOKEN_FILE: str = str(SECRETS_DIR / "token_youtube.json")
YOUTUBE_PRIVACY_STATUS: str = str(get_conf("social_publishing.youtube_privacy_status", "public"))
YOUTUBE_CATEGORY_ID: str = str(get_conf("social_publishing.youtube_category_id", "28"))

FATHOM_BASE_URL: str = "https://api.fathom.ai/external/v1"
FATHOM_EXCLUDED_RECORDING_IDS: list[str] = []
FIREFLIES_API_URL: str = "https://api.fireflies.ai/graphql"
FIREFLIES_QUOTA_MINUTES: int = int(get_conf("fireflies.quota_minutes", 400))
FIREFLIES_ALERT_MINUTES: int = int(get_conf("fireflies.alert_threshold_minutes", 320))
FIREFLIES_MIN_CHARS: int = int(get_conf("fireflies.min_transcript_chars", 40))
FIREFLIES_CLASSIFICATION_RULES: list[dict] = get_conf("fireflies.classification_rules", [])
ARXIV_BASE_URL: str = "http://export.arxiv.org/api/query"

LIBRARY_BASE_DIR: str = os.path.expanduser(settings.LIBRARY_BASE_DIR)

SOURCES_DIR: str = os.path.join(LIBRARY_BASE_DIR, "sources")
EC_MEETINGS_DIR: str = os.path.join(SOURCES_DIR, "ec_meetings")
FATHOM_RAW_DIR: str = os.path.join(SOURCES_DIR, "fathom", "raw")
FATHOM_FMT_DIR: str = os.path.join(SOURCES_DIR, "fathom", "formatted")
FIREFLIES_DIR: str = os.path.join(SOURCES_DIR, "fireflies")
FIREFLIES_RAW_DIR: str = os.path.join(FIREFLIES_DIR, "raw")
FIREFLIES_FMT_DIR: str = os.path.join(FIREFLIES_DIR, "formatted")
FIREFLIES_BLANKS_DIR: str = os.path.join(FIREFLIES_DIR, "blanks")
ONR_TRANSCRIPTS_DIR: str = os.path.join(SOURCES_DIR, "onr_transcripts")
DRAFTS_RESEARCH_TRANSCRIPTS_DIR: str = os.path.join(LIBRARY_BASE_DIR, "drafts", "research", "transcripts")
GITHUB_DATA_DIR: str = os.path.join(SOURCES_DIR, "github")
DISCORD_LOGS_DIR: str = os.path.join(SOURCES_DIR, "discord")

ARTIFACTS_DIR: str = os.path.join(LIBRARY_BASE_DIR, "artifacts")
DIGESTS_DIR: str = os.path.join(ARTIFACTS_DIR, "digests")
SUMMARIES_DIR: str = os.path.join(ARTIFACTS_DIR, "summaries")
ONR_HANDOFF_DIR: str = os.path.join(ARTIFACTS_DIR, "onr_handoffs")
SOCIAL_VIDEOS_DIR: str = os.path.join(ARTIFACTS_DIR, "social_videos")
META_DIR: str = os.path.join(LIBRARY_BASE_DIR, "meta")
CACHE_DIR: str = os.path.join(LIBRARY_BASE_DIR, "cache")
STATE_DIR: str = os.path.join(LIBRARY_BASE_DIR, "state")

FINAL_OUTPUT_DIR: str = os.path.join(LIBRARY_BASE_DIR, "google_docs")


def __getattr__(name):
    if hasattr(settings, name): return getattr(settings, name)
    raise AttributeError(f"module 'config' has no attribute '{name}'")


def _parse_ids(val: str) -> list[int]:
    if not val: return []
    return [int(x.strip()) for x in val.split(",") if x.strip().isdigit()]


_raw_onr_dev_roles = get_conf("discord.onr_dev_role_ids", [])
_onr_dev_ids = sorted(
    set(_parse_ids(settings.ONR_DEV_ROLE_IDS) + [int(r) for r in _raw_onr_dev_roles if str(r).isdigit()])
)

_core_leadership_ids = sorted(
    set(
        _parse_ids(settings.CORE_LEADERSHIP_ROLE_IDS)
        + _parse_ids(settings.EC_ADMIN_ROLE_IDS or settings.CONTEXT_ENGINE_ALLOWED_ROLE_IDS)
    )
)

OPERATION_ROLES: dict[str, list[int]] = {
    "ec_admin": _core_leadership_ids,
    "core_leadership": _core_leadership_ids,
    "onr_dev": _onr_dev_ids,
    "volunteer_technical": _parse_ids(settings.VOLUNTEER_TECHNICAL_ROLE_IDS),
    "volunteer_content": _parse_ids(settings.VOLUNTEER_CONTENT_ROLE_IDS),
}


class DiscordChannelSource(BaseModel):
    key: str
    channel_id: int | None = None
    channel_name: str | None = None
    category_tag: str
    audience_tier: Literal["public", "volunteer", "onr_dev", "ec"] = "ec"


class GitHubRepoSource(BaseModel):
    key: str
    owner: str
    repo: str
    modes: tuple[str, ...]
    audience_tier: Literal["public", "volunteer", "onr_dev", "ec"] = "ec"


_raw_channels = get_conf("discord.channels", [])
DISCORD_CHANNELS: list[DiscordChannelSource] = [DiscordChannelSource(**c) for c in _raw_channels]

_raw_repos = get_conf("github.watch_repos", [])
GITHUB_REPOS: list[GitHubRepoSource] = [GitHubRepoSource(**r) for r in _raw_repos]


def _resolve_channel_ref(ref: int | str) -> int | str:
    if isinstance(ref, str) and not ref.strip().isdigit():
        matched = next((c for c in DISCORD_CHANNELS if c.key == ref), None)
        if matched:
            if matched.channel_id is not None:
                return matched.channel_id
            if matched.channel_name:
                return matched.channel_name
    return ref


_raw_social_channel: int | str = get_conf(
    "social_publishing.review_channel",
    get_conf("social_publishing.social_media_channel", "social-media"),
)
SOCIAL_MEDIA_CHANNEL: int | str = _resolve_channel_ref(_raw_social_channel)
SOCIAL_VIDEO_PLATFORMS: list[str] = list(
    get_conf("social_publishing.platforms", ["linkedin", "youtube", "bluesky"])
)
LINKEDIN_ACCESS_TOKEN: str | None = settings.LINKEDIN_ACCESS_TOKEN
LINKEDIN_AUTHOR_URN: str | None = settings.LINKEDIN_AUTHOR_URN
LINKEDIN_API_VERSION: str = str(get_conf("social_publishing.linkedin_api_version", "202611"))
BLUESKY_HANDLE: str | None = settings.BLUESKY_HANDLE
BLUESKY_APP_PASSWORD: str | None = settings.BLUESKY_APP_PASSWORD
BLUESKY_SERVICE_URL: str = (settings.BLUESKY_SERVICE_URL or "https://bsky.social").rstrip("/")
DISCORD_INVITE_URL: str = str(
    get_conf("social_publishing.discord_invite_url", "https://discord.gg/Xr5jzTQSpC")
)
SOCIAL_VIDEO_FPS: int = int(get_conf("social_publishing.video_fps", 30))
SOCIAL_VIDEO_TRANSITION: str = str(get_conf("social_publishing.video_transition", "smoothleft"))
SOCIAL_VIDEO_XFADE_SECONDS: float = float(get_conf("social_publishing.video_xfade_seconds", 0.50))
SOCIAL_VIDEO_AUDIO_PATH: str | None = get_conf("social_publishing.video_audio_path", None)
MISSION_BOARD_VIDEO_AUDIO_PATH: str | None = get_conf(
    "social_publishing.mission_board_video_audio_path", None
)
SOCIAL_VIDEO_AUDIO_VOLUME: float = float(get_conf("social_publishing.video_audio_volume", 0.55))
SOCIAL_VIDEO_MUSIC_CREDIT: str = str(
    get_conf(
        "social_publishing.video_music_credit",
        '🎵 Music: "Inspiring Optimistic 80s Synth Pop" by Osynthw — https://pixabay.com/music/synthwave-inspiring-optimistic-80s-synth-pop-345070/',
    )
)
MISSION_BOARD_URL: str = str(
    get_conf(
        "social_publishing.mission_board_url",
        "https://open-neuromorphic.org/getting-involved/solving-neuromorphic-computings-key-challenges/",
    )
)
MISSION_BOARD_SCHEDULE_WEEKDAY: int = int(get_conf("social_publishing.mission_board_weekday", 3))
MISSION_BOARD_SCHEDULE_TIME: str = str(get_conf("social_publishing.mission_board_time", "05:00"))
MISSION_BOARD_SCHEDULE_TIMEZONE: str = str(
    get_conf("social_publishing.mission_board_timezone", ONR_POLL_TIMEZONE)
)
MISSION_BOARD_COOLDOWN_WEEKS: int = int(get_conf("social_publishing.mission_board_cooldown_weeks", 8))
MISSION_BOARD_NEW_ISSUE_DAYS: int = int(get_conf("social_publishing.mission_board_new_issue_days", 14))
MISSION_BOARD_WEBSITE_DIR: str | None = get_conf("social_publishing.mission_board_website_dir", None)

DEFAULT_LLM_UPGRADE_POLICY: dict[str, dict[str, str]] = {
    "ec_transcript": {"model": "gemini-4-neon", "thinking_level": "medium", "service_tier": "standard"},
    "core_leadership_transcript": {"model": "gemini-4-neon", "thinking_level": "medium", "service_tier": "standard"},
    "ec": {"model": "gemini-4-neon", "thinking_level": "medium", "service_tier": "standard"},
    "core_leadership": {"model": "gemini-4-neon", "thinking_level": "medium", "service_tier": "standard"},
    "onr-meeting": {"model": "gemini-4-neon", "thinking_level": "medium", "service_tier": "standard"},
    "onr_dev": {"model": "gemini-4-hydrogen", "thinking_level": "medium", "service_tier": "standard"},
    "volunteer": {"model": "gemini-4-hydrogen", "thinking_level": "medium", "service_tier": "standard"},
    "public": {"model": "gemini-4-hydrogen", "thinking_level": "low", "service_tier": "standard"},
}
LLM_UPGRADE_MONTHLY_BUDGET_USD: float = float(get_conf("llm_upgrades.monthly_budget_usd", 6.0))
LLM_UPGRADE_DEFAULT_SERVICE_TIER: str = str(get_conf("llm_upgrades.default_service_tier", "standard"))
LLM_UPGRADE_POLICY: dict[str, dict[str, str]] = get_conf("llm_upgrades.policy", DEFAULT_LLM_UPGRADE_POLICY)
LLM_UPGRADE_SKIP_CATEGORIES: list[str] = list(
    get_conf("llm_upgrades.skip_categories", ["event-coordination", "social-media"])
)
LIBRARY_DASHBOARD_HOST: str = str(get_conf("dashboard.host", "127.0.0.1"))
LIBRARY_DASHBOARD_PORT: int = int(get_conf("dashboard.port", 8765))
