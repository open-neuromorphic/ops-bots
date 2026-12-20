from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Sequence

import google_auth_httplib2
import httplib2
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

import config
from utils import google_api_utils

logger = logging.getLogger(__name__)

VALID_PRIVACY_STATUSES = ("public", "unlisted", "private")
YOUTUBE_TITLE_LIMIT = 100
YOUTUBE_DESCRIPTION_LIMIT = 5000
RETRIABLE_HTTP_STATUSES = (500, 502, 503, 504)
DEFAULT_HTTP_TIMEOUT_SECONDS = 60
DEFAULT_SHORTS_TAGS = (
    "Shorts",
    "NeuromorphicComputing",
    "SpikingNeuralNetworks",
    "OpenScience",
    "AIHardware",
    "EventBasedVision",
    "OpenNeuromorphic",
)


class YouTubeAPIError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        self.status = status
        super().__init__(message)


def is_youtube_configured() -> bool:
    return Path(config.YOUTUBE_TOKEN_FILE).is_file()


def parse_youtube_caption(caption_text: str, fallback_title: str) -> tuple[str, str]:
    """Splits a Discord-editable `Title: ...\\n\\nDescription...` block into YouTube snippet fields."""
    raw = (caption_text or "").strip()
    title = ""
    description = raw

    if raw:
        lines = raw.splitlines()
        first = lines[0].strip()
        if first.lower().startswith("title:"):
            title = first[6:].strip()
            description = "\n".join(lines[1:]).strip()

    if not title:
        title = (fallback_title or "Open Neuromorphic Weekly Top Papers #Shorts").strip()
    if len(title) > YOUTUBE_TITLE_LIMIT:
        title = title[: YOUTUBE_TITLE_LIMIT - 1].rstrip() + "…"
    if len(description) > YOUTUBE_DESCRIPTION_LIMIT:
        description = description[: YOUTUBE_DESCRIPTION_LIMIT - 1].rstrip() + "…"
    return title, description


def _build_youtube_client(creds):
    authed_http = google_auth_httplib2.AuthorizedHttp(
        creds, http=httplib2.Http(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS)
    )
    return build("youtube", "v3", http=authed_http, cache_discovery=False)


def get_authenticated_channel_info() -> dict[str, str]:
    """Fetches the authenticated YouTube channel's title, customUrl, and ID."""
    creds = google_api_utils.get_credentials(
        config.YOUTUBE_TOKEN_FILE, config.YOUTUBE_SCOPES, allow_interactive=False
    )
    service = _build_youtube_client(creds)
    resp = service.channels().list(part="snippet", mine=True).execute()
    items = resp.get("items") or []
    if not items:
        raise YouTubeAPIError("Authenticated Google account does not own a YouTube channel.")
    ch = items[0]
    snippet = ch.get("snippet") or {}
    return {
        "id": str(ch.get("id") or ""),
        "title": str(snippet.get("title") or "Unknown Channel"),
        "custom_url": str(snippet.get("customUrl") or ""),
    }


def _upload_youtube_short_sync(
    mp4_path: Path,
    title: str,
    description: str,
    privacy_status: str,
    category_id: str,
    tags: Sequence[str],
    max_retries: int = 3,
) -> tuple[str, str]:
    if privacy_status not in VALID_PRIVACY_STATUSES:
        raise ValueError(f"Invalid YouTube privacy_status '{privacy_status}'; expected one of {VALID_PRIVACY_STATUSES}.")
    if not mp4_path.is_file():
        raise FileNotFoundError(f"Video file not found: {mp4_path}")

    creds = google_api_utils.get_credentials(
        config.YOUTUBE_TOKEN_FILE, config.YOUTUBE_SCOPES, allow_interactive=False
    )
    if not creds or not creds.valid:
        raise YouTubeAPIError(
            "YouTube OAuth credentials missing or invalid. Run 'python ops/auth_youtube.py' to re-authenticate."
        )

    service = _build_youtube_client(creds)
    body = {
        "snippet": {
            "title": title[:YOUTUBE_TITLE_LIMIT],
            "description": description[:YOUTUBE_DESCRIPTION_LIMIT],
            "categoryId": str(category_id),
            "tags": list(tags),
        },
        "status": {
            "privacyStatus": privacy_status,
            "selfDeclaredMadeForKids": False,
            "embeddable": True,
        },
    }
    media = MediaFileUpload(
        str(mp4_path),
        mimetype="video/mp4",
        chunksize=4 * 1024 * 1024,
        resumable=True,
    )
    request = service.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    attempt = 0
    while response is None:
        try:
            _, response = request.next_chunk()
        except HttpError as err:
            status_code = getattr(err.resp, "status", None)
            if status_code in RETRIABLE_HTTP_STATUSES and attempt < max_retries:
                attempt += 1
                time.sleep(2 ** attempt)
                continue
            raise YouTubeAPIError(f"YouTube API HTTP {status_code}: {err}", status=status_code) from err

    video_id = str((response or {}).get("id") or "").strip()
    if not video_id:
        raise YouTubeAPIError(f"YouTube upload returned no video ID: {response}")

    shorts_url = f"https://youtube.com/shorts/{video_id}"
    logger.info(f"Uploaded YouTube Short {video_id} ({privacy_status}): {shorts_url}")
    return video_id, shorts_url


async def publish_youtube_short(
    mp4_path: Path,
    title: str,
    description: str,
    privacy_status: str | None = None,
    category_id: str | None = None,
    tags: Sequence[str] = DEFAULT_SHORTS_TAGS,
) -> tuple[str, str]:
    """Uploads an MP4 Short via YouTube Data API v3 off the event loop. Returns (video_id, shorts_url)."""
    resolved_privacy = (privacy_status or config.YOUTUBE_PRIVACY_STATUS or "public").strip().lower()
    resolved_category = str(category_id or config.YOUTUBE_CATEGORY_ID or "28")
    return await asyncio.to_thread(
        _upload_youtube_short_sync,
        Path(mp4_path),
        title,
        description,
        resolved_privacy,
        resolved_category,
        tags,
    )
