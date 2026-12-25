#!/usr/bin/env python3
import argparse
import asyncio
import json
import logging
import os
import secrets
import sys
import time
import uuid
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import web
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from context_engine.library_index import ContextLibrary
from models.requests import LLMRequest
from pipeline.summarize.upgrade import (
    UPGRADE_MODEL_CATALOG,
    build_library_inventory,
    get_entry_detail,
    upgrade_entries,
)
from services.http import close_session
from services.llm import GeminiAPIError, _call_gemini

logger = logging.getLogger(__name__)

VALID_MODEL_IDS = {m["id"] for m in UPGRADE_MODEL_CATALOG}
VALID_THINKING = {"minimal", "low", "medium", "high", "xhigh"}
VALID_TIERS = {"standard", "flex"}


def _bad_request(msg: str) -> web.HTTPBadRequest:
    return web.HTTPBadRequest(content_type="application/json", text=json.dumps({"error": msg}))


def _now_hms() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


def _list_host_bundles() -> list[dict[str, Any]]:
    bundles_dir = Path(config.ARTIFACTS_DIR) / "bundles"
    if not bundles_dir.exists():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(bundles_dir.glob("*.xml"), key=lambda x: x.stat().st_mtime, reverse=True)[:20]:
        if not p.is_file():
            continue
        st = p.stat()
        out.append({
            "filename": p.name,
            "size_bytes": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
        })
    return out


async def _run_model_probe(model: str, thinking: str, service_tier: str) -> dict[str, Any]:
    req = LLMRequest(
        task_type="strong",
        prompt="Reply with the single word OK.",
        model_override=model,
        thinking_level=thinking,
        service_tier=service_tier,
        usage_tag="api_probe",
        timeout_seconds=30.0,
    )
    t0 = time.monotonic()
    try:
        resp = await _call_gemini(req, model_override=model, has_fallback=False)
        return {
            "model": model,
            "thinking_level": thinking,
            "service_tier": service_tier,
            "ok": True,
            "http_status": 200,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "resolved_tier": resp.service_tier,
            "reply": resp.content.strip()[:60],
            "input_tokens": resp.input_tokens,
            "output_tokens": resp.output_tokens,
            "cost_usd": resp.estimated_cost_usd,
            "error": None,
        }
    except GeminiAPIError as e:
        return {
            "model": model,
            "thinking_level": thinking,
            "service_tier": service_tier,
            "ok": False,
            "http_status": e.status,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": f"HTTP {e.status}: {e.message}",
        }
    except Exception as e:
        return {
            "model": model,
            "thinking_level": thinking,
            "service_tier": service_tier,
            "ok": False,
            "http_status": None,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": f"{type(e).__name__}: {e}",
        }


def _diagnose_probes(probes: list[dict[str, Any]]) -> str:
    by_key = {(p["model"], p["service_tier"]): p for p in probes}
    h_std = by_key.get(("gemini-4-hydrogen", "standard"))
    h_flex = by_key.get(("gemini-4-hydrogen", "flex"))
    n_std = by_key.get(("gemini-4-neon", "standard"))
    n_flex = by_key.get(("gemini-4-neon", "flex"))

    if n_flex and n_flex["ok"]:
        return "Paid Tier + Flex confirmed: gemini-4-neon (flex, 50% off) is working cleanly."
    if n_std and n_std["ok"] and n_flex and not n_flex["ok"]:
        return "Paid Tier confirmed: gemini-4-neon (standard) works cleanly, while Flex is currently busy — use 'standard' for fast upgrades or 'flex' with patient auto-retry/requeue."
    if h_std and h_std["ok"] and n_std and not n_std["ok"]:
        if n_std.get("http_status") in (403, 429):
            return (
                "Your GEMINI_API_KEY works on gemini-4-hydrogen (Free/Standard) but was rejected on gemini-4-neon (Paid-only). "
                "Check Google AI Studio -> API Keys: ensure secrets/.env uses a key from the Google Cloud project where you claimed your $10/mo Pro billing credits."
            )
        return "gemini-4-hydrogen works, but gemini-4-neon returned an error — inspect exact HTTP error below."
    if h_flex and h_flex["ok"]:
        return "gemini-4-hydrogen (flex) works; inspect Neon errors below."
    if all(not p["ok"] for p in probes):
        return "All probes failed — check GEMINI_API_KEY validity, billing status, and network connectivity."
    return "Partial model access detected — inspect per-model statuses below."


class UpgradeJobManager:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._cancel_event: asyncio.Event | None = None
        self.state: dict[str, Any] = {"status": "idle"}

    def snapshot(self) -> dict[str, Any]:
        return dict(self.state)

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _append_log(self, msg: str) -> None:
        self.state["logs"].append(f"[{_now_hms()}] {msg}")
        self.state["logs"] = self.state["logs"][-100:]
        self.state["last_event_at"] = datetime.now(timezone.utc).isoformat()

    async def start(
        self,
        entry_ids: list[str],
        *,
        model_override: str | None = None,
        thinking_level: str | None = None,
        service_tier: str | None = None,
        max_budget_usd: float | None = None,
        bypass_small: bool = True,
    ) -> dict[str, Any]:
        async with self._lock:
            if self.is_running():
                raise RuntimeError("An upgrade job is already running.")
            job_id = uuid.uuid4().hex[:8]
            self._cancel_event = asyncio.Event()
            self.state = {
                "job_id": job_id,
                "status": "running",
                "started_at": datetime.now(timezone.utc).isoformat(),
                "finished_at": None,
                "last_event_at": datetime.now(timezone.utc).isoformat(),
                "current_index": 0,
                "completed_count": 0,
                "upgraded_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "failed_ids": [],
                "spent_usd": 0.0,
                "total": len(entry_ids),
                "current_title": "",
                "current_profile": "",
                "phase_note": "Starting upgrade batch...",
                "run_options": {
                    "model_override": model_override,
                    "thinking_level": thinking_level,
                    "service_tier": service_tier,
                    "max_budget_usd": max_budget_usd,
                },
                "logs": [],
                "result": None,
                "error": None,
            }
            self._task = asyncio.create_task(
                self._run_job(
                    entry_ids,
                    model_override=model_override,
                    thinking_level=thinking_level,
                    service_tier=service_tier,
                    max_budget_usd=max_budget_usd,
                    bypass_small=bypass_small,
                )
            )
            return self.snapshot()

    async def cancel(self) -> dict[str, Any]:
        if self._cancel_event and self.is_running():
            self._cancel_event.set()
            self.state["phase_note"] = "Cancellation requested — stopping immediately..."
            self._append_log("Cancellation requested by user.")
        return self.snapshot()

    async def _run_job(
        self,
        entry_ids: list[str],
        *,
        model_override: str | None,
        thinking_level: str | None,
        service_tier: str | None,
        max_budget_usd: float | None,
        bypass_small: bool,
    ) -> None:
        async def _on_event(evt: dict[str, Any]) -> None:
            etype = evt.get("type")
            if "completed" in evt:
                self.state["completed_count"] = evt["completed"]
            if etype == "start":
                self.state["current_index"] = evt["index"]
                self.state["current_title"] = evt["title"]
                self.state["current_profile"] = evt["profile"]
                self.state["phase_note"] = f"Generating summary via {evt['profile']}..."
                self._append_log(f"[{evt['index']}/{evt['total']}] Upgrading '{evt['title']}' via {evt['profile']}")
            elif etype == "retry":
                tier_lbl = "Flex capacity" if evt.get("service_tier") == "flex" else "Gemini"
                note = (
                    f"{tier_lbl} busy ({evt['reason']}) — waiting {evt['wait_seconds']:.0f}s "
                    f"before retry {evt['attempt'] + 1}/{evt['max_attempts']} for '{evt['title']}'..."
                )
                self.state["phase_note"] = note
                self._append_log(f"RETRY {evt['entry_id']}: {note}")
            elif etype == "requeue":
                note = (
                    f"Deferred '{evt['title']}' ({evt['reason']}) to pass {evt['next_pass']}/{evt['max_passes']} "
                    f"— cooling down {evt['cooldown_seconds']:.0f}s before continuing..."
                )
                self.state["phase_note"] = note
                self._append_log(f"REQUEUE {evt['entry_id']}: {note}")
            elif etype == "upgraded":
                meta = evt.get("meta") or {}
                self.state["upgraded_count"] += 1
                self.state["spent_usd"] = evt.get("spent_usd", self.state["spent_usd"])
                self.state["phase_note"] = f"Finished '{evt['title']}' (${meta.get('cost_usd', 0):.4f})"
                self._append_log(
                    f"OK {evt['entry_id']}: {meta.get('model_used')} "
                    f"(in={meta.get('input_tokens', 0)}, out={meta.get('output_tokens', 0)}, ${meta.get('cost_usd', 0):.4f})"
                )
            elif etype == "skipped":
                self.state["skipped_count"] += 1
                self._append_log(f"SKIPPED {evt['entry_id']}: {evt.get('reason')}")
            elif etype == "failed":
                self.state["failed_count"] += 1
                if evt["entry_id"] not in self.state["failed_ids"]:
                    self.state["failed_ids"].append(evt["entry_id"])
                err_msg = evt.get("error") or "Unknown error"
                if not self.state["error"]:
                    self.state["error"] = err_msg
                self.state["phase_note"] = f"Failed '{evt['title']}'"
                self._append_log(f"FAILED {evt['entry_id']}: {err_msg}")

        try:
            lib = ContextLibrary()
            res = await upgrade_entries(
                lib,
                entry_ids,
                model_override=model_override,
                thinking_level=thinking_level,
                service_tier=service_tier,
                max_budget_usd=max_budget_usd,
                dry_run=False,
                bypass_small=bypass_small,
                event_cb=_on_event,
                cancel_event=self._cancel_event,
            )
            self.state["result"] = res
            self.state["upgraded_count"] = res["upgraded"]
            self.state["skipped_count"] = res["skipped"]
            self.state["failed_count"] = res["failed"]
            self.state["failed_ids"] = res.get("failed_ids", self.state["failed_ids"])
            self.state["spent_usd"] = res["spent_usd"]

            if res.get("stopped_reason"):
                self._append_log(f"Stopped: {res['stopped_reason']}")
                if not self.state["error"] and res.get("failed", 0) > 0:
                    self.state["error"] = res["stopped_reason"]

            if res.get("stopped_reason") == "cancelled":
                self.state["status"] = "cancelled"
                self.state["phase_note"] = "Cancelled by user."
            elif res.get("failed", 0) > 0 and res.get("upgraded", 0) == 0:
                self.state["status"] = "failed"
                self.state["phase_note"] = "Job failed."
            elif res.get("failed", 0) > 0:
                self.state["status"] = "partial"
                self.state["phase_note"] = f"Completed with {res['failed']} failure(s)."
            else:
                self.state["status"] = "completed"
                self.state["phase_note"] = "All items completed."

            self._append_log(
                f"Done: {res['upgraded']} upgraded, {res['skipped']} skipped, {res['failed']} failed (${res['spent_usd']:.4f})."
            )
        except Exception as e:
            logger.exception(f"Upgrade job crashed: {e}")
            self.state["status"] = "failed"
            self.state["error"] = str(e)
            self.state["phase_note"] = "Job crashed."
            self._append_log(f"Error: {e}")
        finally:
            self.state["finished_at"] = datetime.now(timezone.utc).isoformat()


CSRF_TOKEN_KEY = web.AppKey("csrf_token", str)
JOBS_KEY = web.AppKey("jobs", UpgradeJobManager)


def _parse_upgrade_payload(body: dict[str, Any]) -> dict[str, Any]:
    raw_ids = body.get("entry_ids")
    if not isinstance(raw_ids, list) or not raw_ids or not all(isinstance(x, str) and x.strip() for x in raw_ids):
        raise _bad_request("entry_ids must be a non-empty list of entry ID strings.")

    model = (body.get("model_override") or "").strip() or None
    if model and model not in VALID_MODEL_IDS:
        raise _bad_request(f"Unsupported model_override: {model}")

    thinking = (body.get("thinking_level") or "").strip().lower() or None
    if thinking and thinking not in VALID_THINKING:
        raise _bad_request(f"Unsupported thinking_level: {thinking}")

    tier = (body.get("service_tier") or "").strip().lower() or None
    if tier and tier not in VALID_TIERS:
        raise _bad_request(f"Unsupported service_tier: {tier}")

    raw_cap = body.get("max_budget_usd")
    max_budget: float | None = None
    if raw_cap not in (None, ""):
        try:
            max_budget = float(raw_cap)
            if max_budget < 0:
                raise ValueError
        except (TypeError, ValueError):
            raise _bad_request("max_budget_usd must be a non-negative number.")

    return {
        "entry_ids": [x.strip() for x in raw_ids],
        "model_override": model,
        "thinking_level": thinking,
        "service_tier": tier,
        "max_budget_usd": max_budget,
        "bypass_small": bool(body.get("bypass_small", True)),
    }


def create_app(csrf_token: str | None = None) -> web.Application:
    token = csrf_token or secrets.token_urlsafe(24)
    jobs = UpgradeJobManager()

    @web.middleware
    async def csrf_middleware(request: web.Request, handler):
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            header_tok = request.headers.get("X-ONM-CSRF", "")
            if not secrets.compare_digest(header_tok, token):
                return web.json_response({"error": "Invalid or missing CSRF token."}, status=403)
        return await handler(request)

    app = web.Application(middlewares=[csrf_middleware])
    app[CSRF_TOKEN_KEY] = token
    app[JOBS_KEY] = jobs

    async def handle_index(_request: web.Request) -> web.Response:
        html_path = PROJECT_ROOT / "tool" / "library_dashboard.html"
        if not html_path.is_file():
            return web.Response(text="Dashboard UI missing at tool/library_dashboard.html", status=500)
        raw_html = await asyncio.to_thread(html_path.read_text, encoding="utf-8")
        rendered = raw_html.replace("__ONM_CSRF_TOKEN__", json.dumps(token))
        return web.Response(text=rendered, content_type="text/html")

    async def handle_favicon(_request: web.Request) -> web.StreamResponse:
        logo_path = PROJECT_ROOT / "pipeline" / "video" / "assets" / "ONM-logo.png"
        if logo_path.is_file():
            return web.FileResponse(path=logo_path)
        return web.Response(status=204)

    async def handle_explorer(_request: web.Request) -> web.Response:
        exp_path = PROJECT_ROOT / "tool" / "explorer.html"
        if not exp_path.is_file():
            return web.Response(text="Explorer UI missing at tool/explorer.html", status=404)
        return web.Response(text=await asyncio.to_thread(exp_path.read_text, encoding="utf-8"), content_type="text/html")

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "pid": os.getpid()})

    async def handle_probe(request: web.Request) -> web.Response:
        if not config.GEMINI_API_KEY:
            return web.json_response({"error": "GEMINI_API_KEY is not set in secrets/.env."}, status=400)
        body: dict[str, Any] = {}
        try:
            if request.can_read_body:
                raw = await request.text()
                if raw.strip():
                    body = json.loads(raw)
        except Exception:
            return web.json_response({"error": "Invalid JSON body."}, status=400)

        custom_model = (body.get("model") or "").strip() or None
        if custom_model:
            if custom_model not in VALID_MODEL_IDS:
                raise _bad_request(f"Unsupported model: {custom_model}")
            thinking = (body.get("thinking_level") or "low").strip().lower()
            tier = (body.get("service_tier") or "flex").strip().lower()
            if thinking not in VALID_THINKING or tier not in VALID_TIERS:
                raise _bad_request("Invalid thinking_level or service_tier.")
            targets = [(custom_model, thinking, tier)]
        else:
            targets = [
                ("gemini-4-hydrogen", "low", "standard"),
                ("gemini-4-hydrogen", "low", "flex"),
                ("gemini-4-neon", "low", "standard"),
                ("gemini-4-neon", "low", "flex"),
            ]

        probes = [await _run_model_probe(m, th, tr) for m, th, tr in targets]
        return web.json_response({"probes": probes, "diagnosis": _diagnose_probes(probes)})

    async def handle_inventory(_request: web.Request) -> web.Response:
        inv = await asyncio.to_thread(build_library_inventory, ContextLibrary())
        inv["bundles"] = await asyncio.to_thread(_list_host_bundles)
        inv["job"] = jobs.snapshot()
        inv["gemini_configured"] = bool(config.GEMINI_API_KEY)
        return web.json_response(inv)

    async def handle_entry(request: web.Request) -> web.Response:
        entry_id = request.query.get("id", "").strip()
        compare = request.query.get("compare", "").strip() or None
        if not entry_id:
            return web.json_response({"error": "Missing id query parameter."}, status=400)
        try:
            detail = await asyncio.to_thread(get_entry_detail, ContextLibrary(), entry_id, compare)
            return web.json_response(detail)
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)

    async def handle_estimate(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        params = _parse_upgrade_payload(body)
        plan = await upgrade_entries(ContextLibrary(), dry_run=True, **params)
        return web.json_response(plan)

    async def handle_upgrade(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body."}, status=400)
        params = _parse_upgrade_payload(body)
        try:
            snap = await jobs.start(**params)
            return web.json_response(snap, status=202)
        except RuntimeError as e:
            return web.json_response({"error": str(e), "job": jobs.snapshot()}, status=409)

    async def handle_job(_request: web.Request) -> web.Response:
        return web.json_response(jobs.snapshot())

    async def handle_job_cancel(_request: web.Request) -> web.Response:
        return web.json_response(await jobs.cancel())

    async def handle_bundle_download(request: web.Request) -> web.StreamResponse:
        filename = request.match_info.get("filename", "")
        if Path(filename).name != filename or not filename.endswith(".xml") or "/" in filename or "\\" in filename:
            return web.json_response({"error": "Invalid bundle filename."}, status=400)
        bundles_dir = (Path(config.ARTIFACTS_DIR) / "bundles").resolve()
        target = (bundles_dir / filename).resolve()
        if not target.is_relative_to(bundles_dir) or not target.is_file():
            return web.json_response({"error": "Bundle not found."}, status=404)
        return web.FileResponse(path=target)

    async def on_cleanup(_app: web.Application) -> None:
        if jobs.is_running():
            await jobs.cancel()
        await close_session()

    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/", handle_index)
    app.router.add_get("/favicon.ico", handle_favicon)
    app.router.add_get("/explorer", handle_explorer)
    app.router.add_get("/api/health", handle_health)
    app.router.add_post("/api/probe", handle_probe)
    app.router.add_get("/api/inventory", handle_inventory)
    app.router.add_get("/api/entry", handle_entry)
    app.router.add_post("/api/estimate", handle_estimate)
    app.router.add_post("/api/upgrade", handle_upgrade)
    app.router.add_get("/api/job", handle_job)
    app.router.add_post("/api/job/cancel", handle_job_cancel)
    app.router.add_get("/api/bundles/{filename}", handle_bundle_download)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    load_dotenv(str(config.SECRETS_DIR / ".env"))
    parser = argparse.ArgumentParser(description="ONM Local Library & Summary Upgrade Dashboard")
    parser.add_argument("--host", default=config.LIBRARY_DASHBOARD_HOST, help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=config.LIBRARY_DASHBOARD_PORT, help="Bind port (default: 8765)")
    parser.add_argument("--open", action="store_true", help="Open the dashboard in the default browser.")
    args = parser.parse_args()

    url = f"http://{args.host}:{args.port}/"
    app = create_app()
    if args.open:
        async def _open_browser(_app: web.Application) -> None:
            await asyncio.to_thread(webbrowser.open, url)
        app.on_startup.append(_open_browser)

    logger.info(f"Starting ONM Library Dashboard at {url}")
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
