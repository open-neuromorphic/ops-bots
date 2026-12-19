from __future__ import annotations

import asyncio
import logging
import urllib.parse
from pathlib import Path
from typing import Any

import config
from services.http import get_session

logger = logging.getLogger(__name__)

LINKEDIN_API_BASE = "https://api.linkedin.com"


class LinkedInAPIError(RuntimeError):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(f"LinkedIn API HTTP {status}: {message}")


def is_linkedin_configured() -> bool:
    return bool(config.LINKEDIN_ACCESS_TOKEN and config.LINKEDIN_AUTHOR_URN)


def _rest_headers(access_token: str | None = None, content_type: str | None = "application/json") -> dict[str, str]:
    token = access_token or config.LINKEDIN_ACCESS_TOKEN
    if not token:
        raise ValueError("LINKEDIN_ACCESS_TOKEN is not configured in secrets/.env.")
    headers = {
        "Authorization": f"Bearer {token}",
        "Linkedin-Version": config.LINKEDIN_API_VERSION,
        "X-Restli-Protocol-Version": "2.0.0",
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


async def initialize_video_upload(
    author_urn: str,
    file_size_bytes: int,
    access_token: str | None = None,
) -> dict[str, Any]:
    """Registers a video upload with LinkedIn Videos API and returns uploadInstructions."""
    url = f"{LINKEDIN_API_BASE}/rest/videos?action=initializeUpload"
    payload = {
        "initializeUploadRequest": {
            "owner": author_urn,
            "fileSizeBytes": int(file_size_bytes),
            "uploadCaptions": False,
            "uploadThumbnail": False,
        }
    }
    session = await get_session()
    async with session.post(url, json=payload, headers=_rest_headers(access_token)) as resp:
        if resp.status not in (200, 201):
            err = await resp.text()
            raise LinkedInAPIError(resp.status, err[:500])
        data = await resp.json()
        value = data.get("value") or {}
        if not value.get("video") or not value.get("uploadInstructions"):
            raise LinkedInAPIError(resp.status, f"Malformed initializeUpload response: {str(data)[:300]}")
        return value


async def upload_video_chunks(
    mp4_path: Path,
    upload_instructions: list[dict[str, Any]],
) -> list[str]:
    """Uploads exact inclusive byte ranges to LinkedIn DMS URLs and returns ordered ETags."""
    raw_bytes = await asyncio.to_thread(Path(mp4_path).read_bytes)
    session = await get_session()
    part_ids: list[str] = []

    for idx, instr in enumerate(upload_instructions):
        upload_url = instr["uploadUrl"]
        first_byte = int(instr["firstByte"])
        last_byte = int(instr["lastByte"])
        chunk = raw_bytes[first_byte : last_byte + 1]
        if not chunk:
            raise ValueError(f"Empty video slice for part {idx} ({first_byte}..{last_byte}).")

        async with session.put(
            upload_url,
            data=chunk,
            headers={"Content-Type": "application/octet-stream"},
        ) as resp:
            if resp.status not in (200, 201):
                err = await resp.text()
                raise LinkedInAPIError(resp.status, f"Chunk {idx} upload failed: {err[:300]}")
            etag = resp.headers.get("ETag") or resp.headers.get("etag")
            if not etag:
                raise LinkedInAPIError(resp.status, f"Chunk {idx} response missing ETag header.")
            part_ids.append(etag.strip())

    return part_ids


async def finalize_video_upload(
    video_urn: str,
    upload_token: str,
    uploaded_part_ids: list[str],
    access_token: str | None = None,
) -> None:
    url = f"{LINKEDIN_API_BASE}/rest/videos?action=finalizeUpload"
    payload = {
        "finalizeUploadRequest": {
            "video": video_urn,
            "uploadToken": upload_token or "",
            "uploadedPartIds": uploaded_part_ids,
        }
    }
    session = await get_session()
    async with session.post(url, json=payload, headers=_rest_headers(access_token)) as resp:
        if resp.status not in (200, 201, 204):
            err = await resp.text()
            raise LinkedInAPIError(resp.status, f"finalizeUpload failed: {err[:500]}")


async def wait_for_video_available(
    video_urn: str,
    timeout_seconds: float = 180.0,
    poll_interval: float = 5.0,
    access_token: str | None = None,
) -> str:
    """Polls LinkedIn Videos API until processing finishes (AVAILABLE)."""
    encoded_urn = urllib.parse.quote(video_urn, safe="")
    url = f"{LINKEDIN_API_BASE}/rest/videos/{encoded_urn}"
    headers = _rest_headers(access_token, content_type=None)
    session = await get_session()
    deadline = asyncio.get_running_loop().time() + timeout_seconds

    while True:
        async with session.get(url, headers=headers) as resp:
            if resp.status == 403:
                logger.warning(
                    "LinkedIn token lacks read scope for GET /rest/videos; waiting brief grace period before posting."
                )
                await asyncio.sleep(min(poll_interval, 5.0))
                return "UNKNOWN_UNREADABLE"
            if resp.status != 200:
                err = await resp.text()
                raise LinkedInAPIError(resp.status, f"Video status check failed: {err[:300]}")
            data = await resp.json()
            status = str(data.get("status") or "").upper()
            if status == "AVAILABLE":
                return status
            if status in ("PROCESSING_FAILED", "DELETED"):
                raise LinkedInAPIError(500, f"LinkedIn video processing failed ({status}): {data}")

        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError(f"Timed out waiting for LinkedIn video {video_urn} to become AVAILABLE.")
        await asyncio.sleep(poll_interval)


async def create_video_post(
    author_urn: str,
    video_urn: str,
    commentary: str,
    title: str,
    access_token: str | None = None,
) -> tuple[str, str]:
    """Publishes an organic LinkedIn post referencing an uploaded video URN."""
    url = f"{LINKEDIN_API_BASE}/rest/posts"
    payload = {
        "author": author_urn,
        "commentary": commentary,
        "visibility": "PUBLIC",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "content": {
            "media": {
                "id": video_urn,
                "title": title[:200],
            }
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    session = await get_session()
    async with session.post(url, json=payload, headers=_rest_headers(access_token)) as resp:
        if resp.status not in (200, 201):
            err = await resp.text()
            raise LinkedInAPIError(resp.status, f"create_video_post failed: {err[:500]}")
        post_urn = (resp.headers.get("x-restli-id") or resp.headers.get("X-RestLi-Id") or "").strip()
        if not post_urn:
            try:
                body = await resp.json()
                post_urn = str(body.get("id") or "")
            except Exception:
                post_urn = ""
        post_url = f"https://www.linkedin.com/feed/update/{post_urn}/" if post_urn else "https://www.linkedin.com/feed/"
        return post_urn, post_url


async def publish_linkedin_video(
    mp4_path: Path,
    commentary: str,
    title: str,
    author_urn: str | None = None,
    access_token: str | None = None,
    poll_timeout_seconds: float = 180.0,
    poll_interval_seconds: float = 5.0,
) -> tuple[str, str, str]:
    """End-to-end LinkedIn video upload + organic post publish. Returns (video_urn, post_urn, post_url)."""
    resolved_author = author_urn or config.LINKEDIN_AUTHOR_URN
    if not resolved_author:
        raise ValueError("LINKEDIN_AUTHOR_URN is not configured.")
    mp4 = Path(mp4_path)
    if not await asyncio.to_thread(mp4.is_file):
        raise FileNotFoundError(f"Video file not found: {mp4}")

    file_size = await asyncio.to_thread(lambda: mp4.stat().st_size)
    init = await initialize_video_upload(resolved_author, file_size, access_token=access_token)
    video_urn = init["video"]
    upload_token = init.get("uploadToken") or ""
    instructions = init["uploadInstructions"]

    part_ids = await upload_video_chunks(mp4, instructions)
    await finalize_video_upload(video_urn, upload_token, part_ids, access_token=access_token)
    await wait_for_video_available(
        video_urn,
        timeout_seconds=poll_timeout_seconds,
        poll_interval=poll_interval_seconds,
        access_token=access_token,
    )
    post_urn, post_url = await create_video_post(
        resolved_author, video_urn, commentary, title, access_token=access_token
    )
    return video_urn, post_urn, post_url
