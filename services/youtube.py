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
YOUTUBE_COMMENT_LIMIT = 10000
YOUTUBE_COMMENT_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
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
MISSION_BOARD_SHORTS_TAGS = (
    "Shorts",
    "OpenSource",
    "NeuromorphicComputing",
    "SpikingNeuralNetworks",
    "CollaborationNetwork",
    "HelpWanted",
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
    http = httplib2.Http(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS)
    # Google resumable uploads use HTTP 308 ("Resume Incomplete") without a Location header.
    http.redirect_codes = set(http.redirect_codes) - {308}
    authed_http = google_auth_httplib2.AuthorizedHttp(creds, http=http)
    return build("youtube", "v3", http=authed_http, cache_discovery=False)


def _load_youtube_creds():
    creds = google_api_utils.get_credentials(
        config.YOUTUBE_TOKEN_FILE, config.YOUTUBE_SCOPES, allow_interactive=False
    )
    if not creds or not creds.valid:
        raise YouTubeAPIError(
            "YouTube OAuth credentials missing or invalid. Run 'python ops/auth_youtube.py' to re-authenticate."
        )
    return creds


def _load_youtube_service():
    return _build_youtube_client(_load_youtube_creds())


def get_authenticated_channel_info() -> dict[str, str]:
    """Fetches the authenticated YouTube channel's title, customUrl, and ID."""
    service = _load_youtube_service()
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


def _wait_for_video_processed_sync(
    service,
    video_id: str,
    timeout_seconds: float = 120.0,
    poll_interval: float = 5.0,
) -> tuple[bool, str]:
    """Polls YouTube until processingDetails.processingStatus == 'succeeded' (required for Shorts thumbnails)."""
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    last_state = "unknown"

    while True:
        try:
            resp = service.videos().list(part="processingDetails,status", id=video_id).execute()
            items = resp.get("items") or []
            if items:
                item = items[0]
                proc_status = str((item.get("processingDetails") or {}).get("processingStatus") or "").lower()
                upload_status = str((item.get("status") or {}).get("uploadStatus") or "").lower()
                last_state = proc_status or upload_status or "unknown"
                if proc_status == "succeeded" or upload_status == "processed":
                    return True, last_state
                if proc_status in ("failed", "terminated") or upload_status in ("failed", "rejected", "deleted"):
                    return False, last_state
        except HttpError as err:
            status_code = getattr(err.resp, "status", None)
            logger.debug(f"Transient error polling processing status for {video_id} (HTTP {status_code}): {err}")
            last_state = f"http_{status_code}"

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, f"timeout ({last_state})"
        time.sleep(min(poll_interval, remaining))


def _apply_thumbnail_after_processing_sync(
    video_id: str,
    thumbnail_path: Path,
    wait_timeout_seconds: float = 120.0,
    poll_interval_seconds: float = 5.0,
    service=None,
) -> tuple[bool, str]:
    if not thumbnail_path.is_file():
        return False, f"Thumbnail file not found: `{thumbnail_path.name}`."

    yt = service or _load_youtube_service()
    processed, proc_state = _wait_for_video_processed_sync(
        yt,
        video_id,
        timeout_seconds=wait_timeout_seconds,
        poll_interval=poll_interval_seconds,
    )
    if not processed:
        logger.warning(f"YouTube Short {video_id} did not finish processing in time ({proc_state}); attempting thumbnail anyway.")

    suffix = thumbnail_path.suffix.lower()
    mime = "image/jpeg" if suffix in (".jpg", ".jpeg") else "image/png"
    media = MediaFileUpload(str(thumbnail_path), mimetype=mime, resumable=False)

    try:
        yt.thumbnails().set(videoId=video_id, media_body=media).execute()
    except HttpError as err:
        status_code = getattr(err.resp, "status", None)
        logger.warning(f"Failed to set YouTube thumbnail for {video_id} (HTTP {status_code}): {err}")
        return False, f"Thumbnail upload failed (HTTP {status_code})."

    if processed:
        return True, f"Custom thumbnail set (`{thumbnail_path.name}`)."
    return True, f"Custom thumbnail uploaded (`{thumbnail_path.name}`), though video processing was still `{proc_state}`."


def _post_youtube_comment_sync(
    video_id: str,
    comment_text: str,
    service=None,
) -> tuple[bool, str]:
    text = (comment_text or "").strip()
    if not text:
        return False, "Skipped empty YouTube comment."
    if len(text) > YOUTUBE_COMMENT_LIMIT:
        text = text[: YOUTUBE_COMMENT_LIMIT - 1].rstrip() + "…"

    if service is None:
        creds = _load_youtube_creds()
        if hasattr(creds, "has_scopes") and not creds.has_scopes([YOUTUBE_COMMENT_SCOPE]):
            return (
                False,
                "Comment skipped: token lacks `youtube.force-ssl` scope — re-run `python ops/auth_youtube.py` once to enable auto-comments.",
            )
        yt = _build_youtube_client(creds)
    else:
        yt = service

    body = {
        "snippet": {
            "videoId": video_id,
            "topLevelComment": {
                "snippet": {
                    "textOriginal": text,
                }
            },
        }
    }
    try:
        resp = yt.commentThreads().insert(part="snippet", body=body).execute()
    except HttpError as err:
        status_code = getattr(err.resp, "status", None)
        logger.warning(f"Failed to post YouTube comment on {video_id} (HTTP {status_code}): {err}")
        if status_code in (401, 403):
            return (
                False,
                f"Comment failed (HTTP {status_code}) — verify `youtube.force-ssl` scope via `python ops/auth_youtube.py` and that comments are enabled.",
            )
        return False, f"Comment failed (HTTP {status_code})."

    comment_id = str((resp or {}).get("id") or "").strip()
    logger.info(f"Posted top-level YouTube comment on {video_id} (id={comment_id})")
    return True, "Posted Discord voting comment on Short (pin it in YouTube Studio if desired)."


def _upload_youtube_short_sync(
    mp4_path: Path,
    title: str,
    description: str,
    privacy_status: str,
    category_id: str,
    tags: Sequence[str],
    thumbnail_path: Path | None = None,
    max_retries: int = 3,
) -> tuple[str, str]:
    if privacy_status not in VALID_PRIVACY_STATUSES:
        raise ValueError(f"Invalid YouTube privacy_status '{privacy_status}'; expected one of {VALID_PRIVACY_STATUSES}.")
    if not mp4_path.is_file():
        raise FileNotFoundError(f"Video file not found: {mp4_path}")

    service = _load_youtube_service()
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

    if thumbnail_path is not None:
        ok, thumb_msg = _apply_thumbnail_after_processing_sync(video_id, thumbnail_path, service=service)
        logger.info(f"YouTube thumbnail result for {video_id} (ok={ok}): {thumb_msg}")

    return video_id, shorts_url


async def publish_youtube_short(
    mp4_path: Path,
    title: str,
    description: str,
    privacy_status: str | None = None,
    category_id: str | None = None,
    tags: Sequence[str] = DEFAULT_SHORTS_TAGS,
    thumbnail_path: Path | None = None,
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
        Path(thumbnail_path) if thumbnail_path else None,
    )


async def apply_youtube_short_thumbnail(
    video_id: str,
    thumbnail_path: Path,
    wait_timeout_seconds: float = 120.0,
    poll_interval_seconds: float = 5.0,
) -> tuple[bool, str]:
    """Waits for YouTube Short processing to complete and sets the custom thumbnail off the event loop."""
    return await asyncio.to_thread(
        _apply_thumbnail_after_processing_sync,
        video_id,
        Path(thumbnail_path),
        wait_timeout_seconds,
        poll_interval_seconds,
    )


async def post_youtube_comment(video_id: str, comment_text: str) -> tuple[bool, str]:
    """Posts a top-level comment from the authenticated channel onto a published video."""
    return await asyncio.to_thread(_post_youtube_comment_sync, video_id, comment_text)
