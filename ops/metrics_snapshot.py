#!/usr/bin/env python3
"""
Overarching ONM Cross-Plane Metrics & Analytics CLI.

Default operations are strictly READ-ONLY and aggregate:
1. Google Search Console (rankings, CTR, cannibalization, striking-distance queries, sitemaps)
2. Google Analytics 4 (traffic, landing pages, partner referrals, hub engagement, v1alpha funnels)
3. Cross-plane ONM inventory (Discord members, website guides, partner pipeline from onm-library)
4. Optional YouTube channel totals (via existing token_youtube.json)

Writes private snapshots atomically into ~/Documents/onm-library/state/metrics/.
GA4 Admin mutations (`ga4-setup-workflows`) are DRY-RUN by default and require `--apply` + write token.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from models.meta import atomic_write_text
from services.google_metrics import (
    GA4AdminClient,
    GA4DataClient,
    GSCClient,
    GoogleMetricsError,
    ONM_FUNNEL_PRESETS,
    build_authorized_session,
)


def _load_json_if_exists(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _collect_local_plane_summary() -> dict[str, Any]:
    meta_dir = Path(config.META_DIR)
    cp = _load_json_if_exists(meta_dir / "cross_plane_state.json") or {}
    pipeline = _load_json_if_exists(meta_dir / "partner_pipeline.json") or {}

    discord = cp.get("discord") or {}
    website = cp.get("website") or {}
    sg_counts = (website.get("site_graph") or {}).get("counts") or {}
    partners = pipeline.get("partners") or []
    active_partners = [p for p in partners if p.get("website_status") == "active"]
    preview_partners = [p for p in partners if p.get("website_status") in ("preview", "stashed")]

    return {
        "cross_plane_generated_at": cp.get("generated_at"),
        "discord_human_members": discord.get("human_members"),
        "discord_self_tagged_pct": discord.get("self_tagged_pct"),
        "website_hardware_guides": website.get("hardware_guides_count") or sg_counts.get("hardware"),
        "website_software_guides": website.get("software_guides_count") or sg_counts.get("software"),
        "website_contributors": sg_counts.get("contributors"),
        "website_organizations": sg_counts.get("organizations"),
        "partner_pipeline_total": len(partners),
        "partner_pipeline_active": len(active_partners),
        "partner_pipeline_preview": len(preview_partners),
    }


def _collect_youtube_summary() -> dict[str, Any] | None:
    try:
        from services.youtube import get_authenticated_channel_info, _load_youtube_service

        ch = get_authenticated_channel_info()
        yt = _load_youtube_service()
        resp = yt.channels().list(part="statistics", id=ch["id"]).execute()
        stats = ((resp.get("items") or [{}])[0]).get("statistics") or {}
        return {
            "channel_title": ch.get("title"),
            "channel_id": ch.get("id"),
            "subscribers": int(stats.get("subscriberCount", 0) or 0),
            "views": int(stats.get("viewCount", 0) or 0),
            "videos": int(stats.get("videoCount", 0) or 0),
        }
    except Exception as exc:
        return {"error": str(exc)}


def _resolve_ga4_property(admin: GA4AdminClient, explicit_property_id: str | None = None) -> tuple[str, str | None]:
    prop_id = (explicit_property_id or config.GA4_PROPERTY_ID or "").strip()
    if prop_id:
        streams = admin.list_data_streams(prop_id)
        stream_name = None
        for s in streams:
            web = s.get("webStreamData") or {}
            if str(web.get("measurementId") or "").upper() == config.GA4_MEASUREMENT_ID.upper():
                stream_name = s.get("name")
                break
        if not stream_name and streams:
            stream_name = streams[0].get("name")
        return prop_id, stream_name

    matched = admin.find_property_by_measurement_id(config.GA4_MEASUREMENT_ID)
    if not matched:
        raise GoogleMetricsError(
            f"Could not auto-discover GA4 property for Measurement ID '{config.GA4_MEASUREMENT_ID}'. "
            "Set analytics.ga4_property_id in bot_config.json or pass --property-id."
        )
    return matched["property_id"], matched.get("data_stream")


def render_markdown_report(snapshot: dict[str, Any]) -> str:
    lines: list[str] = [
        "# Open Neuromorphic Cross-Plane Metrics Snapshot",
        "",
        f"- **Generated (UTC):** `{snapshot.get('generated_at')}`",
        f"- **Lookback Window:** `{snapshot.get('lookback_days')} days`",
        "",
    ]

    local = snapshot.get("local_planes") or {}
    lines.extend([
        "## 1. Community & Ecosystem Baseline",
        f"- **Discord Human Members:** {local.get('discord_human_members', 'n/a')} ({local.get('discord_self_tagged_pct', 'n/a')}% self-tagged)",
        f"- **Website Inventory:** {local.get('website_hardware_guides', 'n/a')} hardware guides, {local.get('website_software_guides', 'n/a')} software guides, {local.get('website_contributors', 'n/a')} contributors, {local.get('website_organizations', 'n/a')} organizations",
        f"- **Partner Pipeline:** {local.get('partner_pipeline_active', 0)} active / {local.get('partner_pipeline_preview', 0)} preview ({local.get('partner_pipeline_total', 0)} tracked)",
        "",
    ])

    yt = snapshot.get("youtube")
    if isinstance(yt, dict) and not yt.get("error"):
        lines.extend([
            "## 2. YouTube Reach",
            f"- **Channel:** {yt.get('channel_title')} | **Subscribers:** {yt.get('subscribers')} | **Total Views:** {yt.get('views')} | **Videos:** {yt.get('videos')}",
            "",
        ])

    gsc = snapshot.get("gsc")
    lines.append("## 3. Google Search Console (SEO Authority)")
    if not isinstance(gsc, dict) or gsc.get("error"):
        lines.append(f"- *Unavailable:* `{(gsc or {}).get('error', 'not collected')}`")
    else:
        tot = gsc.get("totals") or {}
        deltas = gsc.get("deltas_pct") or {}
        lines.append(
            f"- **Site Totals ({gsc['date_range']['start_date']} to {gsc['date_range']['end_date']}):** "
            f"**{tot.get('clicks', 0)} clicks** ({deltas.get('clicks', 'n/a')}% vs prior), "
            f"**{tot.get('impressions', 0)} impressions** ({deltas.get('impressions', 'n/a')}% vs prior), "
            f"CTR `{tot.get('ctr_pct', 0)}%`, Avg Position `{tot.get('position', 0)}`"
        )
        hub_sum = (gsc.get("hub_page") or {}).get("summary")
        if hub_sum:
            lines.append(
                f"- **Hub (`/neuromorphic-computing/`):** {hub_sum['clicks']} clicks, "
                f"{hub_sum['impressions']} impressions, CTR `{hub_sum['ctr_pct']}%`, Avg Pos `{hub_sum['position']}`"
            )
        else:
            lines.append("- **Hub (`/neuromorphic-computing/`):** Not in top 100 pages by clicks/impressions yet.")

        gen_ai = gsc.get("generative_ai")
        if isinstance(gen_ai, dict) and not gen_ai.get("error"):
            lines.append(
                f"- **Generative AI (subset of overall, `scope=generativeAi`):** "
                f"**{gen_ai.get('clicks', 0)} clicks** ({gen_ai.get('click_share_pct', 0)}% of total), "
                f"**{gen_ai.get('impressions', 0)} impressions** ({gen_ai.get('impression_share_pct', 0)}% of total), "
                f"CTR `{gen_ai.get('ctr_pct', 0)}%`"
            )

        competing = (gsc.get("head_term_cannibalization") or {}).get("pages_competing_for_keyword") or []
        if competing:
            lines.extend(["", "### Pages Competing for `neuromorphic computing`", "| Page | Clicks | Impressions | CTR % | Avg Pos |", "| :--- | ---: | ---: | ---: | ---: |"])
            for p in competing[:8]:
                lines.append(f"| `{p['page']}` | {p['clicks']} | {p['impressions']} | {p['ctr_pct']}% | {p['avg_position']} |")

        striking = gsc.get("striking_distance_queries") or []
        if striking:
            lines.extend(["", "### Striking-Distance Queries (Positions 4–20)", "| Query | Clicks | Impressions | CTR % | Position |", "| :--- | ---: | ---: | ---: | ---: |"])
            for q in striking[:12]:
                lines.append(f"| {q['query']} | {q['clicks']} | {q['impressions']} | {q['ctr_pct']}% | {q['position']} |")
    lines.append("")

    ga4 = snapshot.get("ga4")
    lines.append("## 4. Google Analytics 4 (Behavior, Referrals & Funnels)")
    if not isinstance(ga4, dict) or ga4.get("error"):
        lines.append(f"- *Unavailable:* `{(ga4 or {}).get('error', 'not collected')}`")
    else:
        gt = ga4.get("totals") or {}
        lines.append(
            f"- **Site Totals ({ga4['date_range']['start_date']} to {ga4['date_range']['end_date']}):** "
            f"**{gt.get('activeUsers', 0)} active users**, **{gt.get('sessions', 0)} sessions**, "
            f"**{gt.get('screenPageViews', 0)} pageviews**, engagement rate `{round(float(gt.get('engagementRate', 0)) * 100, 1)}%`"
        )
        hub_ga = ga4.get("hub_page")
        if hub_ga:
            lines.append(
                f"- **Hub (`/neuromorphic-computing/`):** {hub_ga.get('screenPageViews', 0)} views, "
                f"{hub_ga.get('activeUsers', 0)} users, engagement `{round(float(hub_ga.get('engagementRate', 0)) * 100, 1)}%`, "
                f"avg session `{round(float(hub_ga.get('averageSessionDuration', 0)), 1)}s`"
            )
        refs = ga4.get("top_referral_sources") or []
        if refs:
            lines.extend(["", "### Top Referral Sources (Partner Link Impact)", "| Source | Sessions | Active Users | Engaged Sessions |", "| :--- | ---: | ---: | ---: |"])
            for r in refs[:12]:
                lines.append(f"| `{r.get('sessionSource', '')}` | {r.get('sessions', 0)} | {r.get('activeUsers', 0)} | {r.get('engagedSessions', 0)} |")

        site_searches = ga4.get("top_site_searches") or []
        if site_searches:
            lines.extend(["", "### Top On-Site Searches", "| Search Term | Searches | Users |", "| :--- | ---: | ---: |"])
            for s in site_searches[:15]:
                lines.append(f"| `{s.get('searchTerm', '')}` | {s.get('eventCount', 0)} | {s.get('totalUsers', 0)} |")

        zero_searches = ga4.get("zero_result_site_searches") or []
        if zero_searches:
            lines.extend(["", "### Zero-Result Site Searches (Content Gaps)", "| Search Term | Searches | Users |", "| :--- | ---: | ---: |"])
            for s in zero_searches[:15]:
                lines.append(f"| `{s.get('searchTerm', '')}` | {s.get('eventCount', 0)} | {s.get('totalUsers', 0)} |")

        surface_clicks = ga4.get("ecosystem_surface_clicks") or []
        if surface_clicks:
            lines.extend(["", "### Ecosystem Outbound Clicks by Surface", "| Surface | Clicks | Users |", "| :--- | ---: | ---: |"])
            for s in surface_clicks[:15]:
                lines.append(f"| `{s.get('surface', '')}` | {s.get('clicks', 0)} | {s.get('users', 0)} |")

        project_clicks = ga4.get("ecosystem_project_clicks") or []
        if project_clicks:
            lines.extend(["", "### Ecosystem Outbound Clicks by Project", "| Project Slug | Surface | Clicks | Users |", "| :--- | :--- | ---: | ---: |"])
            for p in project_clicks[:15]:
                lines.append(f"| `{p.get('project_slug', '')}` | `{p.get('surface', '')}` | {p.get('clicks', 0)} | {p.get('users', 0)} |")

        video_starts = ga4.get("video_starts") or []
        if video_starts:
            lines.extend(["", "### Embedded YouTube Video Starts", "| Video ID | Starts | Users |", "| :--- | ---: | ---: |"])
            for v in video_starts[:15]:
                lines.append(f"| `{v.get('video_id', '')}` | {v.get('starts', 0)} | {v.get('users', 0)} |")

        funnels = ga4.get("funnels") or {}
        if funnels:
            lines.append("")
            lines.append("### GA4 Funnels")
            for fname, fdata in funnels.items():
                if fdata.get("error"):
                    lines.append(f"- **`{fname}`:** error: `{fdata['error']}`")
                else:
                    step_summary = " -> ".join(
                        f"{s.get('funnelStepName', 'Step')}: {s.get('activeUsers', 0)} users ({round(float(s.get('funnelStepCompletionRate', 0)) * 100, 1)}%)"
                        for s in (fdata.get("steps") or [])
                    )
                    lines.append(f"- **`{fname}`:** {step_summary or 'no data'}")
    lines.append("")
    return "\n".join(lines)


def write_snapshot_artifacts(snapshot: dict[str, Any], out_dir: Path | None = None) -> dict[str, str]:
    target_dir = out_dir or Path(config.METRICS_STATE_DIR)
    history_dir = target_dir / "history"
    history_dir.mkdir(parents=True, exist_ok=True)

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    latest_json = target_dir / "latest_snapshot.json"
    history_json = history_dir / f"{today_str}.json"
    latest_md = target_dir / "latest_report.md"

    serialized = json.dumps(snapshot, indent=2, sort_keys=False) + "\n"
    report_md = render_markdown_report(snapshot)

    atomic_write_text(latest_json, serialized)
    atomic_write_text(history_json, serialized)
    atomic_write_text(latest_md, report_md)
    return {"latest_json": str(latest_json), "history_json": str(history_json), "latest_md": str(latest_md)}


def cmd_check_auth(args: argparse.Namespace) -> int:
    session = build_authorized_session(write=args.write)
    results: dict[str, Any] = {"mode": "write" if args.write else "readonly"}

    gsc = GSCClient(session, allow_write=args.write)
    try:
        sites = gsc.list_sites()
        results["gsc"] = {"ok": True, "sites": sites}
    except GoogleMetricsError as exc:
        results["gsc"] = {"ok": False, "error": str(exc)}

    admin = GA4AdminClient(session, allow_write=args.write)
    prop_id = None
    try:
        prop_id, stream_name = _resolve_ga4_property(admin, args.property_id)
        results["ga4_admin"] = {"ok": True, "property_id": prop_id, "data_stream": stream_name}
    except GoogleMetricsError as exc:
        results["ga4_admin"] = {"ok": False, "error": str(exc)}

    if prop_id:
        ga4 = GA4DataClient(session)
        try:
            rows = ga4.run_report(prop_id, start_date="7daysAgo", end_date="yesterday", metrics=["activeUsers"], limit=1)
            results["ga4_data"] = {"ok": True, "sample_7d": rows[0] if rows else {}}
        except GoogleMetricsError as exc:
            results["ga4_data"] = {"ok": False, "error": str(exc)}
    else:
        results["ga4_data"] = {"ok": False, "error": "Skipped because GA4 property_id was not resolved."}

    print(json.dumps(results, indent=2))
    return 0 if results["gsc"]["ok"] and results["ga4_data"]["ok"] else 1


def cmd_snapshot(args: argparse.Namespace) -> int:
    session = build_authorized_session(write=False)
    snapshot: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "lookback_days": args.days,
        "local_planes": _collect_local_plane_summary(),
    }

    if not args.skip_gsc:
        gsc = GSCClient(session)
        try:
            resolved_site = gsc.resolve_site_url(args.site_url or config.GSC_SITE_URL)
            snapshot["gsc"] = gsc.summarize_seo_snapshot(resolved_site, days=args.days)
        except GoogleMetricsError as exc:
            snapshot["gsc"] = {"error": str(exc)}

    if not args.skip_ga4:
        admin = GA4AdminClient(session)
        ga4 = GA4DataClient(session)
        try:
            prop_id, _ = _resolve_ga4_property(admin, args.property_id)
            snapshot["ga4"] = ga4.summarize_ga4_snapshot(
                prop_id, days=args.days, run_funnels=not args.skip_funnels
            )
        except GoogleMetricsError as exc:
            snapshot["ga4"] = {"error": str(exc)}

    if args.with_youtube:
        snapshot["youtube"] = _collect_youtube_summary()

    if not args.no_write:
        paths = write_snapshot_artifacts(snapshot, Path(args.out_dir) if args.out_dir else None)
        snapshot["written_artifacts"] = paths

    if args.json:
        print(json.dumps(snapshot, indent=2))
    else:
        print(render_markdown_report(snapshot))
    return 0


def cmd_cannibalization(args: argparse.Namespace) -> int:
    session = build_authorized_session(write=False)
    gsc = GSCClient(session)
    site_url = gsc.resolve_site_url(args.site_url or config.GSC_SITE_URL)
    report = gsc.analyze_cannibalization(site_url, keyword=args.keyword, days=args.days)
    print(json.dumps(report, indent=2))
    return 0


def cmd_funnel(args: argparse.Namespace) -> int:
    session = build_authorized_session(write=False)
    admin = GA4AdminClient(session)
    prop_id, _ = _resolve_ga4_property(admin, args.property_id)
    ga4 = GA4DataClient(session)

    if args.steps_json:
        steps = json.loads(Path(args.steps_json).read_text(encoding="utf-8"))
        open_funnel = args.open_funnel
    else:
        preset = ONM_FUNNEL_PRESETS[args.preset]
        steps = preset["steps"]
        open_funnel = args.open_funnel or bool(preset.get("isOpenFunnel", False))

    from services.google_metrics import _date_window

    start_date, end_date = _date_window(args.days, end_offset_days=1)
    result = ga4.run_funnel_report(
        prop_id, start_date=start_date, end_date=end_date, steps=steps, is_open_funnel=open_funnel
    )
    print(json.dumps(result, indent=2))
    return 0


def cmd_inspect_url(args: argparse.Namespace) -> int:
    session = build_authorized_session(write=False)
    gsc = GSCClient(session)
    site_url = gsc.resolve_site_url(args.site_url or config.GSC_SITE_URL)
    res = gsc.inspect_url(site_url, args.url)
    print(json.dumps(res, indent=2))
    return 0


def cmd_site_searches(args: argparse.Namespace) -> int:
    session = build_authorized_session(write=False)
    admin = GA4AdminClient(session)
    prop_id, _ = _resolve_ga4_property(admin, args.property_id)
    ga4 = GA4DataClient(session)
    report = ga4.query_site_searches(prop_id, days=args.days, limit=args.limit)
    print(json.dumps(report, indent=2))
    return 0


def _resolve_snapshot_source(source: str, year: int | None = None) -> Path:
    metrics_dir = Path(config.METRICS_STATE_DIR)
    if source == "latest":
        return metrics_dir / "latest_snapshot.json"
    if source == "annual":
        reports_dir = metrics_dir / "reports"
        if year is not None:
            return reports_dir / str(year) / f"annual_snapshot_{year}.json"
        if reports_dir.is_dir():
            candidates = sorted(reports_dir.glob("*/annual_snapshot_*.json"), reverse=True)
            if candidates:
                return candidates[0]
        return reports_dir / str(datetime.now(timezone.utc).year) / f"annual_snapshot_{datetime.now(timezone.utc).year}.json"
    return Path(source).expanduser()


def _truncate_json_lists(obj: Any, limit: int) -> Any:
    if limit <= 0:
        return obj
    if isinstance(obj, list):
        trimmed = [_truncate_json_lists(item, limit) for item in obj[:limit]]
        if len(obj) > limit:
            trimmed.append({"_truncated": f"{len(obj) - limit} more item(s); pass --limit 0 for all"})
        return trimmed
    if isinstance(obj, dict):
        return {k: _truncate_json_lists(v, limit) for k, v in obj.items()}
    return obj


def _summarize_snapshot_index(data: dict[str, Any]) -> dict[str, Any]:
    index: dict[str, Any] = {}
    for k, v in data.items():
        if isinstance(v, dict):
            sub_info: dict[str, str] = {}
            for sk, sv in v.items():
                if isinstance(sv, list):
                    sub_info[sk] = f"list[{len(sv)}]"
                elif isinstance(sv, dict):
                    sub_info[sk] = f"dict[{len(sv)}]"
                else:
                    sub_info[sk] = repr(sv)[:60]
            index[k] = sub_info
        elif isinstance(v, list):
            index[k] = f"list[{len(v)}]"
        else:
            index[k] = v
    return index


def cmd_query(args: argparse.Namespace) -> int:
    src_path = _resolve_snapshot_source(args.source, args.year)
    if not src_path.is_file():
        raise GoogleMetricsError(f"Snapshot file not found: {src_path}")
    data = json.loads(src_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise GoogleMetricsError(f"Snapshot root is not a JSON object: {src_path}")

    if not args.section:
        out = {
            "source_path": str(src_path),
            "generated_at": data.get("generated_at"),
            "index": _summarize_snapshot_index(data),
        }
        print(json.dumps(out, indent=2))
        return 0

    cur: Any = data
    for part in args.section.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            avail = list(cur.keys()) if isinstance(cur, dict) else []
            raise GoogleMetricsError(
                f"Section path '{args.section}' not found at '{part}'. Available keys: {avail}"
            )
    payload = _truncate_json_lists(cur, args.limit)
    print(json.dumps({"source_path": str(src_path), "section": args.section, "data": payload}, indent=2))
    return 0


def cmd_sections(args: argparse.Namespace) -> int:
    session = build_authorized_session(write=False)
    admin = GA4AdminClient(session)
    prop_id, _ = _resolve_ga4_property(admin, args.property_id)
    ga4 = GA4DataClient(session)
    report = ga4.query_section_breakdown(prop_id, days=args.days, top_pages_limit=args.limit)
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    dr = report["date_range"]
    lines = [
        f"## ONM GA4 Section Breakdown ({dr['start_date']} to {dr['end_date']})",
        "",
        "| Section | Pages | Views | Engaged Sessions | Eng Hours |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for s in report["sections"]:
        lines.append(
            f"| `{s['section']}` | {s['distinct_pages']} | {s['views']} | {s['engaged_sessions']} | {s['engagement_hours']} |"
        )
    if report["top_pages_by_reading_hours"]:
        lines.extend(["", f"### Top Pages (top {len(report['top_pages_by_reading_hours'])})", "| Page | Section | Views | Eng Hours |", "| :--- | :--- | ---: | ---: |"])
        for p in report["top_pages_by_reading_hours"]:
            lines.append(f"| `{p['page_path']}` | `{p['section']}` | {p['views']} | {p['engagement_hours']} |")
    print("\n".join(lines))
    return 0


def cmd_surfaces_and_videos(args: argparse.Namespace) -> int:
    session = build_authorized_session(write=False)
    admin = GA4AdminClient(session)
    prop_id, _ = _resolve_ga4_property(admin, args.property_id)
    ga4 = GA4DataClient(session)
    report = ga4.query_surface_and_video_events(prop_id, days=args.days, limit=args.limit)
    print(json.dumps(report, indent=2))
    return 0


def cmd_ga4_setup_workflows(args: argparse.Namespace) -> int:
    require_write = bool(args.apply)
    session = build_authorized_session(write=require_write)
    admin = GA4AdminClient(session, allow_write=require_write)
    prop_id, stream_name = _resolve_ga4_property(admin, args.property_id)
    if not stream_name:
        raise GoogleMetricsError(f"No web data stream found for GA4 property '{prop_id}'.")
    outcome = admin.apply_onm_workflows(prop_id, stream_name, dry_run=not args.apply)
    print(json.dumps(outcome, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ONM Overarching Metrics & Analytics CLI (GSC + GA4 + Cross-Plane).")
    sub = parser.add_subparsers(dest="command")

    p_snap = sub.add_parser("snapshot", help="Collect read-only GSC + GA4 + cross-plane metrics snapshot.")
    p_snap.add_argument("--days", type=int, default=config.ANALYTICS_DEFAULT_LOOKBACK_DAYS)
    p_snap.add_argument("--site-url", default=None)
    p_snap.add_argument("--property-id", default=None)
    p_snap.add_argument("--skip-gsc", action="store_true")
    p_snap.add_argument("--skip-ga4", action="store_true")
    p_snap.add_argument("--skip-funnels", action="store_true")
    p_snap.add_argument("--with-youtube", action="store_true")
    p_snap.add_argument("--no-write", action="store_true")
    p_snap.add_argument("--out-dir", default=None)
    p_snap.add_argument("--json", action="store_true")

    p_chk = sub.add_parser("check-auth", help="Verify GSC, GA4 Admin, and GA4 Data API connectivity.")
    p_chk.add_argument("--write", action="store_true")
    p_chk.add_argument("--property-id", default=None)

    p_can = sub.add_parser("cannibalization", help="Analyze which pages compete for a keyword in GSC.")
    p_can.add_argument("--keyword", default="neuromorphic computing")
    p_can.add_argument("--days", type=int, default=28)
    p_can.add_argument("--site-url", default=None)

    p_fun = sub.add_parser("funnel", help="Run a read-only GA4 v1alpha funnel report.")
    p_fun.add_argument("--preset", choices=sorted(ONM_FUNNEL_PRESETS.keys()), default="hub_to_guides")
    p_fun.add_argument("--steps-json", default=None, help="Path to custom JSON array of GA4 FunnelStep objects.")
    p_fun.add_argument("--open-funnel", action="store_true")
    p_fun.add_argument("--days", type=int, default=28)
    p_fun.add_argument("--property-id", default=None)

    p_ins = sub.add_parser("inspect-url", help="Inspect indexation status of a URL via GSC URL Inspection API.")
    p_ins.add_argument("url")
    p_ins.add_argument("--site-url", default=None)

    p_srch = sub.add_parser("site-searches", help="List top on-site search terms (and zero-result content gaps) from GA4.")
    p_srch.add_argument("--days", type=int, default=28)
    p_srch.add_argument("--limit", type=int, default=50)
    p_srch.add_argument("--property-id", default=None)

    p_qry = sub.add_parser("query", help="Offline compact query over cached annual_snapshot or latest_snapshot JSON.")
    p_qry.add_argument("--source", default="annual", help="'annual', 'latest', or an explicit JSON path.")
    p_qry.add_argument("--year", type=int, default=None, help="Year for --source annual (defaults to latest available).")
    p_qry.add_argument("--section", default=None, help="Dotted key path (e.g. ga4.sections, ga4.outbound_current, youtube). Omit for section index.")
    p_qry.add_argument("--limit", type=int, default=20, help="Max items per list in returned slice (0 for unlimited).")

    p_sec = sub.add_parser("sections", help="Live read-only GA4 pageview/engagement breakdown grouped by ONM website section.")
    p_sec.add_argument("--days", type=int, default=28)
    p_sec.add_argument("--limit", type=int, default=15, help="Max top pages to include.")
    p_sec.add_argument("--property-id", default=None)
    p_sec.add_argument("--json", action="store_true")

    p_sv = sub.add_parser("surfaces-and-videos", help="Live read-only GA4 ecosystem_outbound_click surface/project and video_start counts.")
    p_sv.add_argument("--days", type=int, default=28)
    p_sv.add_argument("--limit", type=int, default=50)
    p_sv.add_argument("--property-id", default=None)

    p_wf = sub.add_parser(
        "ga4-setup-workflows",
        help="Plan (dry-run default) or apply (--apply) standard ONM GA4 Event Creation Rules, Key Events & Custom Dimensions.",
    )
    p_wf.add_argument("--property-id", default=None)
    p_wf.add_argument("--apply", action="store_true", help="Actually create missing GA4 rules/key events (requires write token).")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmd = args.command or "snapshot"
    if args.command is None:
        args = parser.parse_args(["snapshot"])

    dispatch = {
        "snapshot": cmd_snapshot,
        "check-auth": cmd_check_auth,
        "cannibalization": cmd_cannibalization,
        "funnel": cmd_funnel,
        "inspect-url": cmd_inspect_url,
        "site-searches": cmd_site_searches,
        "query": cmd_query,
        "sections": cmd_sections,
        "surfaces-and-videos": cmd_surfaces_and_videos,
        "ga4-setup-workflows": cmd_ga4_setup_workflows,
    }
    try:
        return dispatch[cmd](args)
    except GoogleMetricsError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
