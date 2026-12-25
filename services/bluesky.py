from __future__ import annotations

import asyncio
import logging
import re
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import config
from services.http import get_session

logger = logging.getLogger(__name__)

BLUESKY_VIDEO_SERVICE = "https://video.bsky.app"
BLUESKY_POST_LIMIT = 300
BLUESKY_ALT_LIMIT = 1000

_URL_RE = re.compile(r"https?://[^\s<>()]+")
_TAG_RE = re.compile(r"(?<!\w)#([A-Za-z][A-Za-z0-9_]{0,63})")
_THREAD_SPLIT_RE = re.compile(r"\n\s*---\s*\n")


class BlueskyAPIError(RuntimeError):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(f"Bluesky API HTTP {status}: {message}")


def is_bluesky_configured() -> bool:
    return bool(config.BLUESKY_HANDLE and config.BLUESKY_APP_PASSWORD)


def parse_bluesky_thread(caption_text: str, max_chars: int = BLUESKY_POST_LIMIT) -> list[str]:
    """Splits a Discord-editable `---`-delimited thread block into <= 300-char Bluesky posts."""
    raw = (caption_text or "").replace("\r\n", "\n").strip()
    if not raw:
        return []
    parts = [p.strip() for p in _THREAD_SPLIT_RE.split(raw) if p.strip()]
    clipped: list[str] = []
    for part in parts:
        if len(part) > max_chars:
            part = part[: max(0, max_chars - 1)].rstrip() + "…"
        clipped.append(part)
    return clipped


def extract_facets(text: str) -> list[dict[str, Any]]:
    """Extracts UTF-8 byte-indexed AT Protocol link and hashtag facets."""
    facets: list[dict[str, Any]] = []
    url_spans: list[tuple[int, int]] = []

    for m in _URL_RE.finditer(text):
        raw_url = m.group(0)
        trimmed = raw_url.rstrip(".,;:!?)'\"")
        if not trimmed:
            continue
        start_ch = m.start()
        end_ch = start_ch + len(trimmed)
        url_spans.append((start_ch, end_ch))
        facets.append({
            "index": {
                "byteStart": len(text[:start_ch].encode("utf-8")),
                "byteEnd": len(text[:end_ch].encode("utf-8")),
            },
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": trimmed}],
        })

    for m in _TAG_RE.finditer(text):
        start_ch, end_ch = m.start(), m.end()
        if any(u_start <= start_ch < u_end for u_start, u_end in url_spans):
            continue
        facets.append({
            "index": {
                "byteStart": len(text[:start_ch].encode("utf-8")),
                "byteEnd": len(text[:end_ch].encode("utf-8")),
            },
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": m.group(1)}],
        })

    facets.sort(key=lambda f: f["index"]["byteStart"])
    return facets


def resolve_pds_endpoint(session_data: dict[str, Any], fallback_url: str) -> str:
    """Extracts the account's real PDS endpoint from createSession's didDoc."""
    did_doc = session_data.get("didDoc") or {}
    for svc in did_doc.get("service") or []:
        if not isinstance(svc, dict):
            continue
        stype = svc.get("type")
        sid = str(svc.get("id") or "")
        endpoint = svc.get("serviceEndpoint")
        if endpoint and (stype == "AtprotoPersonalDataServer" or sid.endswith("#atproto_pds")):
            return str(endpoint).rstrip("/")
    return fallback_url.rstrip("/")


async def create_session(
    handle: str,
    app_password: str,
    service_url: str,
) -> tuple[str, str, str, str]:
    """Authenticates via AT Protocol createSession. Returns (did, handle, access_jwt, pds_url)."""
    base = service_url.rstrip("/")
    url = f"{base}/xrpc/com.atproto.server.createSession"
    session = await get_session()
    async with session.post(url, json={"identifier": handle, "password": app_password}) as resp:
        if resp.status != 200:
            err = await resp.text()
            raise BlueskyAPIError(resp.status, f"createSession failed: {err[:400]}")
        data = await resp.json()

    did = str(data.get("did") or "")
    resolved_handle = str(data.get("handle") or handle)
    access_jwt = str(data.get("accessJwt") or "")
    if not did or not access_jwt:
        raise BlueskyAPIError(200, f"Malformed createSession response: {str(data)[:300]}")
    pds_url = resolve_pds_endpoint(data, base)
    return did, resolved_handle, access_jwt, pds_url


async def get_upload_service_token(pds_url: str, access_jwt: str) -> str:
    """Requests a short-lived uploadBlob service auth JWT scoped to the user's real PDS host."""
    pds_host = urllib.parse.urlparse(pds_url).hostname
    if not pds_host:
        raise ValueError(f"Could not extract hostname from PDS URL: {pds_url}")
    aud = f"did:web:{pds_host}"
    exp = int(time.time()) + 30 * 60
    url = f"{pds_url.rstrip('/')}/xrpc/com.atproto.server.getServiceAuth"
    params = {"aud": aud, "lxm": "com.atproto.repo.uploadBlob", "exp": str(exp)}
    headers = {"Authorization": f"Bearer {access_jwt}"}
    session = await get_session()
    async with session.get(url, params=params, headers=headers) as resp:
        if resp.status != 200:
            err = await resp.text()
            raise BlueskyAPIError(resp.status, f"getServiceAuth failed: {err[:400]}")
        data = await resp.json()
    token = str(data.get("token") or "")
    if not token:
        raise BlueskyAPIError(200, "getServiceAuth returned empty token.")
    return token


async def upload_video_blob(
    did: str,
    mp4_path: Path,
    service_token: str,
    poll_timeout_seconds: float = 180.0,
    poll_interval_seconds: float = 3.0,
) -> dict[str, Any]:
    """Uploads an MP4 to video.bsky.app and polls getJobStatus until the processed blob is ready."""
    raw_bytes = await asyncio.to_thread(Path(mp4_path).read_bytes)
    session = await get_session()
    upload_url = f"{BLUESKY_VIDEO_SERVICE}/xrpc/app.bsky.video.uploadVideo"
    params = {"did": did, "name": Path(mp4_path).name}
    headers = {
        "Authorization": f"Bearer {service_token}",
        "Content-Type": "video/mp4",
        "Content-Length": str(len(raw_bytes)),
    }

    async with session.post(upload_url, params=params, data=raw_bytes, headers=headers) as resp:
        try:
            data = await resp.json()
        except Exception:
            data = {"message": await resp.text()}
        if resp.status not in (200, 201, 409):
            raise BlueskyAPIError(resp.status, f"uploadVideo failed: {str(data)[:400]}")
        if resp.status == 409 and not (data.get("jobId") or (data.get("jobStatus") or {}).get("jobId")):
            raise BlueskyAPIError(resp.status, f"uploadVideo conflict: {str(data)[:400]}")

    job_status = data.get("jobStatus") if isinstance(data.get("jobStatus"), dict) else data
    if job_status.get("blob"):
        return job_status["blob"]

    job_id = str(job_status.get("jobId") or data.get("jobId") or "")
    if not job_id:
        raise BlueskyAPIError(200, f"uploadVideo returned neither blob nor jobId: {str(data)[:300]}")

    status_url = f"{BLUESKY_VIDEO_SERVICE}/xrpc/app.bsky.video.getJobStatus"
    poll_headers = {"Authorization": f"Bearer {service_token}"}
    deadline = asyncio.get_running_loop().time() + poll_timeout_seconds

    while True:
        async with session.get(status_url, params={"jobId": job_id}, headers=poll_headers) as resp:
            if resp.status != 200:
                err = await resp.text()
                raise BlueskyAPIError(resp.status, f"getJobStatus failed: {err[:400]}")
            poll_data = await resp.json()

        js = poll_data.get("jobStatus") or poll_data
        if js.get("blob"):
            return js["blob"]
        state = str(js.get("state") or "")
        if state == "JOB_STATE_FAILED":
            raise BlueskyAPIError(500, f"Bluesky video processing failed: {js.get('error') or js.get('message') or js}")

        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError(f"Timed out waiting for Bluesky video job {job_id} (last state={state}).")
        await asyncio.sleep(poll_interval_seconds)


async def create_post_record(
    pds_url: str,
    did: str,
    access_jwt: str,
    text: str,
    embed: dict[str, Any] | None = None,
    reply: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Creates a single app.bsky.feed.post record and returns (uri, cid)."""
    record: dict[str, Any] = {
        "$type": "app.bsky.feed.post",
        "text": text,
        "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    facets = extract_facets(text)
    if facets:
        record["facets"] = facets
    if embed:
        record["embed"] = embed
    if reply:
        record["reply"] = reply

    url = f"{pds_url.rstrip('/')}/xrpc/com.atproto.repo.createRecord"
    payload = {"repo": did, "collection": "app.bsky.feed.post", "record": record}
    headers = {"Authorization": f"Bearer {access_jwt}", "Content-Type": "application/json"}
    session = await get_session()
    async with session.post(url, json=payload, headers=headers) as resp:
        if resp.status not in (200, 201):
            err = await resp.text()
            raise BlueskyAPIError(resp.status, f"createRecord failed: {err[:400]}")
        data = await resp.json()

    uri = str(data.get("uri") or "")
    cid = str(data.get("cid") or "")
    if not uri or not cid:
        raise BlueskyAPIError(resp.status, f"Malformed createRecord response: {str(data)[:300]}")
    return uri, cid


async def publish_bluesky_video_thread(
    mp4_path: Path,
    posts: Sequence[str],
    alt_text: str = "",
    aspect_width: int = 1080,
    aspect_height: int = 1350,
    handle: str | None = None,
    app_password: str | None = None,
    service_url: str | None = None,
    poll_timeout_seconds: float = 180.0,
    poll_interval_seconds: float = 3.0,
) -> tuple[str, str, int]:
    """Uploads an MP4 to Bluesky and publishes a self-reply thread. Returns (root_uri, post_url, posted_count)."""
    resolved_handle = (handle or config.BLUESKY_HANDLE or "").strip()
    resolved_pw = (app_password or config.BLUESKY_APP_PASSWORD or "").strip()
    resolved_service = (service_url or config.BLUESKY_SERVICE_URL or "https://bsky.social").strip()
    if not resolved_handle or not resolved_pw:
        raise ValueError("BLUESKY_HANDLE and BLUESKY_APP_PASSWORD must be configured in secrets/.env.")

    clean_posts = [p.strip() for p in posts if p and p.strip()]
    if not clean_posts:
        raise ValueError("Cannot publish an empty Bluesky thread.")

    mp4 = Path(mp4_path)
    if not await asyncio.to_thread(mp4.is_file):
        raise FileNotFoundError(f"Video file not found: {mp4}")

    did, auth_handle, access_jwt, pds_url = await create_session(resolved_handle, resolved_pw, resolved_service)
    service_token = await get_upload_service_token(pds_url, access_jwt)
    blob = await upload_video_blob(
        did=did,
        mp4_path=mp4,
        service_token=service_token,
        poll_timeout_seconds=poll_timeout_seconds,
        poll_interval_seconds=poll_interval_seconds,
    )

    video_embed: dict[str, Any] = {
        "$type": "app.bsky.embed.video",
        "video": blob,
        "aspectRatio": {"width": int(aspect_width), "height": int(aspect_height)},
    }
    if alt_text.strip():
        video_embed["alt"] = alt_text.strip()[:BLUESKY_ALT_LIMIT]

    root_uri, root_cid = await create_post_record(pds_url, did, access_jwt, clean_posts[0], embed=video_embed)
    root_ref = {"uri": root_uri, "cid": root_cid}
    parent_ref = root_ref
    posted_count = 1

    for reply_text in clean_posts[1:]:
        try:
            r_uri, r_cid = await create_post_record(
                pds_url,
                did,
                access_jwt,
                reply_text,
                reply={"root": root_ref, "parent": parent_ref},
            )
            parent_ref = {"uri": r_uri, "cid": r_cid}
            posted_count += 1
        except Exception as reply_err:
            logger.warning(f"Bluesky thread reply {posted_count + 1}/{len(clean_posts)} failed after root post: {reply_err}")
            break

    rkey = root_uri.rsplit("/", 1)[-1]
    post_url = f"https://bsky.app/profile/{auth_handle}/post/{rkey}"
    logger.info(f"Published Bluesky video thread ({posted_count}/{len(clean_posts)} posts): {post_url}")
    return root_uri, post_url, posted_count
