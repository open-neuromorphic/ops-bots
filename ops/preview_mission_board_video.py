#!/usr/bin/env python3
"""
Offline/live preview renderer for the weekly ONM Mission Board social video.
Scans Collaboration Network + Mission Board GitHub repos (or reuses --sample / --latest / --edition)
and renders stills, MP4s, and captions into tmp/mission_board_preview/.
"""
import argparse
import asyncio
import logging
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import config
from models.social import MissionBoardIssueItem, MissionBoardWindow, WeeklyMissionBoardExport
from pipeline.mission_board.collector import build_weekly_mission_board_export
from pipeline.video.caption import build_caption_for_platform
from pipeline.video.formats import FORMATS
from pipeline.video.renderer import (
    asset_path,
    load_audio_tracks,
    render_slides_async,
    render_video_edition_async,
    resolve_music_credit,
)
from services.http import close_session


def find_latest_mission_board_export(videos_dir: Path | None = None) -> tuple[str, Path] | None:
    root = Path(videos_dir or config.SOCIAL_VIDEOS_DIR)
    if not root.exists():
        return None
    matches = sorted(
        (p for p in root.glob("*/mission_board_export.json") if p.is_file()),
        key=lambda p: (p.parent.name, p.stat().st_mtime),
        reverse=True,
    )
    if not matches:
        return None
    return matches[0].parent.name, matches[0]


def build_sample_export(now: datetime | None = None) -> WeeklyMissionBoardExport:
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    start = ref - timedelta(days=7)
    specs = [
        (
            "GeNN", "genn", "genn-team/genn", "C++", True, True, 752,
            "Include problematic code in ErrorHandler reports",
            "When GeNN raises a code-generation error, attach the offending snippet to the ErrorHandler message so users can debug custom neuron models faster.",
            "GPU-accelerated simulator for large-scale spiking neural networks.",
            ["good first issue", "enhancement"], True, False, False, 14, "good_first_issue", "Good First Issue", 104.0,
            "good first issue, unassigned, Collab Network",
        ),
        (
            "NIR", "neuromorphic-intermediate-representation", "neuromorphs/NIR", "Python", True, True, 136,
            "Add an (opset) version to Python objects",
            "Expose an opset/schema version attribute on NIR graph nodes to keep serialization and cross-framework tooling forward-compatible.",
            "Community-driven Neuromorphic Intermediate Representation standard.",
            ["good first issue", "help wanted"], True, True, False, 40, "good_first_and_help_wanted", "Good First + Help", 98.0,
            "good first issue + help wanted, unassigned, Collab Network",
        ),
        (
            "Faery", "faery", "aestream/faery", "Rust", True, True, 3,
            "Add UDP I/O",
            "Add streaming UDP input and output sinks so live event-based cameras can feed directly into Faery pipelines and downstream visualizations.",
            "High-performance library for processing event-based camera data.",
            ["help wanted", "enhancement"], False, True, False, 120, "help_wanted", "Help Wanted", 84.0,
            "help wanted, unassigned, Collab Network",
        ),
        (
            "Brian", "brian", "brian-team/brian2", "Python", True, True, 1972,
            "Network.store() raises AttributeError with run_at operation",
            "EventClock is missing _set_t_update_dt when storing a network that includes a run_at operation. Add the hook and a regression test.",
            "Flexible equation-based simulator for spiking neural networks.",
            ["bug"], False, False, True, 2, "new_issue", "New Issue", 78.0,
            "created this week, unassigned, Collab Network",
        ),
        (
            "AEStream", "aestream", "aestream/aestream", "C++", True, False, 94,
            "Test AEStream on Windows",
            "Run the existing build and test matrix on Windows, document any toolchain quirks, and help stabilize cross-platform installation.",
            "High-performance streaming library for event-based data.",
            ["good first issue", "help wanted"], True, True, False, 200, "good_first_and_help_wanted", "Good First + Help", 74.0,
            "good first issue + help wanted, unassigned, Collab Network",
        ),
    ]
    items = [
        MissionBoardIssueItem(
            rank=idx,
            item_id=f"{repo}#{num}",
            project_name=name,
            project_slug=slug,
            project_description=pdesc,
            project_url="https://open-neuromorphic.org/neuromorphic-computing/software/",
            repo=repo,
            repo_language=lang,
            is_collab_network=is_cn,
            is_mission_board=is_mb,
            number=num,
            title=title,
            summary=summary,
            url=f"https://github.com/{repo}/issues/{num}",
            labels=tags,
            display_tags=tags,
            has_good_first_issue=has_gfi,
            has_help_wanted=has_hw,
            is_new=is_new,
            created_at=(ref - timedelta(days=age_days)).isoformat(),
            updated_at=(ref - timedelta(days=min(age_days, 10))).isoformat(),
            comments_count=1,
            assignee_count=0,
            priority_tier=tier,
            priority_badge=badge,
            score=score,
            selection_reason=reason,
        )
        for idx, (
            name, slug, repo, lang, is_cn, is_mb, num, title, summary, pdesc,
            tags, has_gfi, has_hw, is_new, age_days, tier, badge, score, reason,
        ) in enumerate(specs, start=1)
    ]
    return WeeklyMissionBoardExport(
        series="mission_board",
        note="Synthetic 5-issue Mission Board preview fixture.",
        generated_at=ref.isoformat(),
        window=MissionBoardWindow(days=7, start_utc=start.isoformat(), end_utc=ref.isoformat()),
        mission_board_url=config.MISSION_BOARD_URL,
        total_projects_scanned=13,
        total_candidates_evaluated=len(items),
        limit=5,
        items=items,
    )


async def resolve_preview_export(args: argparse.Namespace) -> tuple[WeeklyMissionBoardExport, str]:
    if args.sample:
        return build_sample_export(), "built-in sample fixture (--sample)"

    if args.edition:
        exp_path = Path(config.SOCIAL_VIDEOS_DIR) / args.edition / "mission_board_export.json"
        if not exp_path.is_file():
            raise SystemExit(f"❌ Mission Board export not found: {exp_path}")
        return WeeklyMissionBoardExport.model_validate_json(exp_path.read_text(encoding="utf-8")), f"edition {args.edition}"

    if args.latest:
        latest = find_latest_mission_board_export()
        if not latest:
            raise SystemExit(f"❌ No saved Mission Board editions found in {config.SOCIAL_VIDEOS_DIR}")
        ed_id, exp_path = latest
        return WeeklyMissionBoardExport.model_validate_json(exp_path.read_text(encoding="utf-8")), f"latest edition {ed_id}"

    website_dir = Path(args.website_dir).expanduser() if args.website_dir else None
    export = await build_weekly_mission_board_export(limit=args.limit, website_dir=website_dir)
    return export, "live GitHub Mission Board + Collaboration Network scan"


def _print_selection_table(export: WeeklyMissionBoardExport, source_desc: str) -> None:
    print(f"📦 Preview Source: {source_desc}")
    print(
        f"🔍 Scanned {export.total_projects_scanned} project(s), evaluated {export.total_candidates_evaluated} eligible issue(s)."
    )
    print(f"🎯 Selected {len(export.items)} issue(s):")
    print(f"   {'#':<3} {'Project':<20} {'Issue':<42} {'Tier':<18} {'Age':<10} {'Score':<6} Reason")
    print(f"   {'-' * 120}")
    now = datetime.now(timezone.utc)
    for it in export.items:
        try:
            cdt = datetime.fromisoformat(it.created_at.replace("Z", "+00:00"))
            days = int(max(0.0, (now - cdt).total_seconds()) // 86400)
            age_str = f"{days}d" if days < 60 else f"{cdt:%Y-%m-%d}"
        except ValueError:
            age_str = "-"
        issue_ref = f"{it.repo}#{it.number}"
        print(
            f"   {it.rank:<3} {it.project_name[:19]:<20} {issue_ref[:41]:<42} {it.priority_badge[:17]:<18} "
            f"{age_str:<10} {it.score:<6.1f} {it.selection_reason}"
        )
        print(f"       ↳ {it.title[:96]}")


async def _run(args: argparse.Namespace) -> None:
    if args.list_audio:
        tracks = load_audio_tracks()
        if not tracks:
            print("No tracks configured in pipeline/video/assets/audio/tracks.json.")
            return
        print(f"🎵 Configured Audio Tracks ({len(tracks)}):")
        for tr in tracks:
            fn = str(tr.get("filename") or "")
            exists = asset_path("audio", fn).is_file()
            status = "OK" if exists else "MISSING"
            series_str = ", ".join(tr.get("series") or [])
            print(
                f"   [{status}] {tr.get('id', fn):<20} | series=[{series_str}] | vol={tr.get('volume', '-')}"
                f" | {tr.get('title', fn)} by {tr.get('artist', 'Unknown')}"
            )
        return

    try:
        export, source_desc = await resolve_preview_export(args)
    finally:
        await close_session()

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    export_path = out_dir / "mission_board_export.json"
    export_path.write_text(export.model_dump_json(indent=2), encoding="utf-8")

    _print_selection_table(export, source_desc)

    targets = sorted(FORMATS.keys()) if args.target == "all" else [args.target]
    data = export.model_dump()
    preview_seed = args.edition or export.generated_at[:10]
    open_target: Path | None = None

    for target in targets:
        stills_dir = out_dir / f"stills_{target}"
        audio_track_name: str | None = None
        if args.stills_only:
            slides = await render_slides_async(
                data=data, stills_dir=stills_dir, target=target, series="mission_board"
            )
            print(f"\n🖼️ [{target}] Rendered {len(slides)} PNG still(s) into: {stills_dir}")
            open_target = open_target or stills_dir
        else:
            out_mp4 = out_dir / f"preview_{target}.mp4"
            res = await render_video_edition_async(
                data=data,
                out_mp4=out_mp4,
                stills_dir=stills_dir,
                target=target,
                silent_audio=not args.no_audio,
                audio_path=args.audio,
                audio_volume=args.audio_volume,
                series="mission_board",
                audio_seed=preview_seed,
            )
            audio_track_name = res.audio_track
            size_mb = res.file_size_bytes / (1024 * 1024)
            print(
                f"\n🎬 [{target}] Rendered MP4: {res.out_mp4} "
                f"({len(res.slide_names)} slides, {res.duration_seconds:.1f}s, {size_mb:.2f} MB)"
            )
            if res.audio_track:
                vol_note = f"vol={args.audio_volume:.2f}" if args.audio_volume is not None else "track default vol"
                print(f"   🎵 Audio Track: {res.audio_track} ({vol_note})")
            elif not args.no_audio:
                print("   ⚠️ Audio Track: silent fallback")
            print(f"   🖼️ Stills saved: {stills_dir}")
            open_target = open_target or res.out_mp4

        if args.no_audio and not args.audio:
            credit_arg = ""
        elif audio_track_name:
            credit_arg = resolve_music_credit(audio_track_name, series="mission_board")
        elif args.stills_only:
            credit_arg = resolve_music_credit(args.audio or "rock-music-501706", series="mission_board")
        else:
            credit_arg = ""
        caption = build_caption_for_platform(target, export, music_credit=credit_arg)
        cap_path = out_dir / f"caption_{target}.txt"
        cap_path.write_text(caption + "\n", encoding="utf-8")
        print(f"   📝 Caption saved: {cap_path} ({len(caption)} chars)")
        print(f"\n--- {target.upper()} CAPTION PREVIEW ---\n{caption}\n")

    if args.open and open_target is not None:
        opener = shutil.which("xdg-open") or shutil.which("open")
        if opener:
            subprocess.Popen([opener, str(open_target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    parser = argparse.ArgumentParser(
        description="Preview weekly ONM Mission Board social video slides, MP4s, and captions."
    )
    src = parser.add_mutually_exclusive_group()
    src.add_argument("--latest", action="store_true", help="Reuse the most recent saved Mission Board edition.")
    src.add_argument("--edition", type=str, default=None, help="Use a saved Mission Board edition ID.")
    src.add_argument("--sample", action="store_true", help="Use the built-in 5-issue sample fixture.")
    parser.add_argument("--website-dir", default=None, help="Optional path to open-neuromorphic.github.io checkout.")
    parser.add_argument("--limit", type=int, default=5, help="Max issues to feature (default: 5).")
    parser.add_argument(
        "--target", default="all", choices=["all", *sorted(FORMATS.keys())], help="Video format target (default: all)."
    )
    parser.add_argument("--stills-only", action="store_true", help="Only render PNG stills (skips FFmpeg stitching).")
    parser.add_argument("--list-audio", action="store_true", help="List available tracks from tracks.json and exit.")
    parser.add_argument("--audio", default=None, help="Optional audio file path or track id from tracks.json.")
    parser.add_argument(
        "--audio-volume", type=float, default=None, help="Override background music volume multiplier (default: per-track)."
    )
    parser.add_argument("--no-audio", action="store_true", help="Omit audio stream entirely.")
    parser.add_argument(
        "--out-dir", default="tmp/mission_board_preview", help="Output scratch directory."
    )
    parser.add_argument("--open", action="store_true", help="Open rendered video or stills folder.")
    args = parser.parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
