#!/usr/bin/env python3
"""
Zero-argument offline preview renderer for the ONR weekly social video.
Builds a [T-14d, T-7d) cohort from local onr.db (or reuses the latest saved edition /
built-in realistic sample) and renders stills, MP4, and caption into tmp/weekly_preview/.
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
from models.onr import WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from pipeline.onr.handoff import determine_tier
from pipeline.onr.orchestrator import onr_papers_store, onr_stats_store
from pipeline.onr.weekly_digest import (
    FEED_STATUSES,
    format_authors_display,
    get_tuesday_cohort_bounds,
    rank_weekly_items,
)
from pipeline.video.caption import build_caption_for_platform
from pipeline.video.formats import FORMATS
from pipeline.video.renderer import render_slides_async, render_video_edition_async
from services.arxiv import clean_latex, format_license_uri, is_permissive_open_license


def find_latest_edition_export(videos_dir: Path | None = None) -> tuple[str, Path] | None:
    root = Path(videos_dir or config.SOCIAL_VIDEOS_DIR)
    if not root.exists():
        return None
    matches = sorted(
        (p for p in root.glob("*/top5_export.json") if p.is_file()),
        key=lambda p: (p.parent.name, p.stat().st_mtime),
        reverse=True,
    )
    if not matches:
        return None
    return matches[0].parent.name, matches[0]


def build_local_db_export(
    *,
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
    days: int = 7,
    min_age_days: int = 7,
    limit: int = 5,
    permissive_only: bool = True,
    all_time: bool = False,
    now: datetime | None = None,
) -> WeeklyTopPapersExport:
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    if all_time:
        win_start = datetime(2020, 1, 1, tzinfo=timezone.utc)
        win_end = ref
        exclusive_end = False
    elif start_utc is not None and end_utc is not None:
        win_start = start_utc.astimezone(timezone.utc)
        win_end = end_utc.astimezone(timezone.utc)
        exclusive_end = True
    else:
        win_end = ref - timedelta(days=min_age_days)
        win_start = win_end - timedelta(days=days)
        exclusive_end = min_age_days > 0

    candidates: list[WeeklyTopPaperItem] = []
    for state in onr_stats_store.list_all():
        if state.arxiv_id == "latest_paper" or state.status not in FEED_STATUSES:
            continue
        try:
            proposed_dt = datetime.fromisoformat(state.proposed_at.replace("Z", "+00:00"))
            if proposed_dt.tzinfo is None:
                proposed_dt = proposed_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue

        if proposed_dt < win_start:
            continue
        if exclusive_end and proposed_dt >= win_end:
            continue
        if not exclusive_end and proposed_dt > win_end:
            continue

        paper = onr_papers_store.get(state.arxiv_id)
        if not paper:
            continue
        if permissive_only and not is_permissive_open_license(paper.license):
            continue

        candidates.append(
            WeeklyTopPaperItem(
                arxiv_id=paper.arxiv_id,
                title=clean_latex(paper.title),
                authors=paper.authors,
                authors_display=format_authors_display(paper.authors),
                abstract=paper.summary,
                url=paper.url,
                pdf_url=paper.pdf_url,
                published_date=paper.published_date,
                license=paper.license,
                license_display=format_license_uri(paper.license),
                onr_tier=determine_tier(paper.license),
                poster=paper.submitted_by,
                proposed_at=state.proposed_at,
                status=state.status,
                message_id=state.message_id,
                thread_id=state.thread_id,
                flame_count=state.thumbs_up,
                thread_messages=state.thread_messages,
                participant_count=len(state.participants),
                engagement_display=f"🔥 {state.thumbs_up} Votes | 💬 {state.thread_messages} Comments",
            )
        )

    ranked = rank_weekly_items(candidates, limit=limit)
    return WeeklyTopPapersExport(
        note="Offline local preview export from onr.db (permissive open-access only).",
        generated_at=ref.isoformat(),
        window=WeeklyWindow(
            days=days,
            min_age_days=min_age_days,
            start_utc=win_start.isoformat(),
            end_utc=win_end.isoformat(),
        ),
        guild_id=config.DISCORD_GUILD_ID,
        channel_id=0,
        channel_name="research-feed",
        discussion_channel_name="research",
        discussion_duration_hours=config.ONR_DISCUSSION_HOURS,
        total_candidates_in_window=len(candidates),
        limit=limit,
        items=ranked,
    )


def build_sample_export(now: datetime | None = None) -> WeeklyTopPapersExport:
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    start_utc, end_utc, _ = get_tuesday_cohort_bounds(reference_dt=ref)
    specs = [
        (
            "2612.00101",
            "NIR2FPGA: Compiling Dataflow Accelerators from the Neuromorphic Intermediate Representation",
            ["Michail Rontionov", "Francisco Ayala Le Brun", "Nassim Beladel", "David Thomas", "Charlotte Frenkel", "Jason Eshraghian"],
            "We present an end-to-end compiler translating Neuromorphic Intermediate Representation graphs directly into streaming FPGA dataflow architectures with cycle-accurate spiking fidelity.",
            "http://creativecommons.org/licenses/by/4.0/",
            5, 3, 2, "active",
        ),
        (
            "2612.00102",
            "NeuroLoom: Modeling Cortical Microcircuits with Spiking Neural Networks",
            ["Sunkalp Chandra", "Gautham Korrapati", "Dheeraj Chintapalli", "Seungyong Yang", "Saketh Satti", "Priya Nair"],
            "NeuroLoom introduces a modular sparse-connectivity runtime for simulating multi-layer cortical microcircuits at sub-millisecond temporal resolution across commodity accelerators.",
            "http://creativecommons.org/licenses/by-sa/4.0/",
            4, 1, 1, "active",
        ),
        (
            "2612.00103",
            "Talk to look: Modulating spiking-based visual attention through keyword spotting on FPGA",
            ["Rayane Rocha", "Paolo Ritirato", "Piotr Wzorek", "Tomasz Kryjak", "Karla Stepanova", "Marco Rossi"],
            "An event-driven multimodal pipeline pairing low-power acoustic keyword spotting with dynamic spatial attention gating for real-time neuromorphic vision sensors.",
            "http://creativecommons.org/licenses/by/4.0/",
            3, 0, 0, "proposed",
        ),
        (
            "2612.00104",
            "Model Predictive Control with Spatial Semantic Pointers",
            ["Jens Egholm Pedersen", "Graeme Damberger", "Chris Eliasmith", "Peter Michael Furlong"],
            "We formulate continuous-space model predictive control using Spatial Semantic Pointers, demonstrating low-latency trajectory planning on spiking neuromorphic hardware.",
            "http://creativecommons.org/publicdomain/zero/1.0/",
            2, 2, 2, "completed",
        ),
        (
            "2612.00105",
            "Algorithmic error mitigation for Quantum Vector Symbolic Architectures through iterative retraining",
            ["Fabio Cumbo", "Varun Puram", "Bryan Raubenolt", "Jayadev Joshi", "Abu Kaisar Mohammad Masum", "Elena Vance", "Liam Chen"],
            "Iterative noise-aware retraining substantially improves hypervector recall accuracy on near-term noisy quantum and neuromorphic co-processors.",
            "http://creativecommons.org/licenses/by/4.0/",
            1, 0, 0, "expired",
        ),
    ]
    items = [
        WeeklyTopPaperItem(
            rank=idx,
            arxiv_id=aid,
            title=title,
            authors=authors,
            authors_display=format_authors_display(authors),
            abstract=abstract,
            url=f"https://arxiv.org/abs/{aid}",
            pdf_url=f"https://arxiv.org/pdf/{aid}",
            published_date=start_utc.isoformat(),
            license=lic,
            license_display=format_license_uri(lic),
            onr_tier=determine_tier(lic),
            poster="auto",
            proposed_at=start_utc.isoformat(),
            status=status,
            message_id=1000 + idx,
            flame_count=flames,
            thread_messages=msgs,
            participant_count=parts,
            engagement_display=f"🔥 {flames} Votes | 💬 {msgs} Comments",
        )
        for idx, (aid, title, authors, abstract, lic, flames, msgs, parts, status) in enumerate(specs, start=1)
    ]
    return WeeklyTopPapersExport(
        note="Synthetic 5-paper preview sample (permissive open-access only).",
        generated_at=ref.isoformat(),
        window=WeeklyWindow(days=7, min_age_days=7, start_utc=start_utc.isoformat(), end_utc=end_utc.isoformat()),
        guild_id=0,
        channel_id=0,
        channel_name="research-feed",
        discussion_channel_name="research",
        discussion_duration_hours=config.ONR_DISCUSSION_HOURS,
        total_candidates_in_window=len(items),
        limit=5,
        items=items,
    )


def resolve_preview_export(args: argparse.Namespace) -> tuple[WeeklyTopPapersExport, str]:
    if args.sample:
        return build_sample_export(), "built-in sample fixture (--sample)"

    if args.edition:
        exp_path = Path(config.SOCIAL_VIDEOS_DIR) / args.edition / "top5_export.json"
        if not exp_path.is_file():
            raise SystemExit(f"❌ Edition export not found: {exp_path}")
        return WeeklyTopPapersExport.model_validate_json(exp_path.read_text(encoding="utf-8")), f"edition {args.edition}"

    if args.latest:
        latest = find_latest_edition_export()
        if not latest:
            raise SystemExit(f"❌ No saved editions found in {config.SOCIAL_VIDEOS_DIR}")
        ed_id, exp_path = latest
        return WeeklyTopPapersExport.model_validate_json(exp_path.read_text(encoding="utf-8")), f"latest edition {ed_id}"

    if args.days is not None or args.min_age is not None:
        days = args.days if args.days is not None else 7
        min_age = args.min_age if args.min_age is not None else 7
        exp = build_local_db_export(days=days, min_age_days=min_age, limit=args.limit)
        return exp, f"local onr.db rolling [T-{days + min_age}d, T-{min_age}d)"

    start_utc, end_utc, edition_id = get_tuesday_cohort_bounds()
    exp = build_local_db_export(start_utc=start_utc, end_utc=end_utc, days=7, min_age_days=7, limit=args.limit)
    if exp.items:
        return exp, f"local onr.db Tuesday cohort ({edition_id}, T-14d..T-7d)"

    latest = find_latest_edition_export()
    if latest:
        ed_id, exp_path = latest
        return WeeklyTopPapersExport.model_validate_json(exp_path.read_text(encoding="utf-8")), f"latest saved edition ({ed_id})"

    recent = build_local_db_export(days=30, min_age_days=0, limit=args.limit)
    if recent.items:
        return recent, "local onr.db recent 30d fallback"

    any_db = build_local_db_export(all_time=True, limit=args.limit)
    if any_db.items:
        return any_db, "local onr.db all-time fallback"

    return build_sample_export(), "built-in sample fixture (onr.db empty)"


async def _run(args: argparse.Namespace) -> None:
    export, source_desc = resolve_preview_export(args)
    out_dir = Path(args.out_dir).expanduser().resolve()
    stills_dir = out_dir / "stills"
    out_dir.mkdir(parents=True, exist_ok=True)

    export_path = out_dir / "top5_export.json"
    export_path.write_text(export.model_dump_json(indent=2), encoding="utf-8")

    print(f"📦 Preview Source: {source_desc}")
    print(f"📄 Selected {len(export.items)} permissive paper(s) (of {export.total_candidates_in_window} eligible):")
    for it in export.items:
        print(f"   #{it.rank} [{it.license_display}] 🔥{it.flame_count} 💬{it.thread_messages} — {it.arxiv_id}: {it.title[:80]}")

    data = export.model_dump()
    if args.stills_only:
        slides = await render_slides_async(data=data, stills_dir=stills_dir, target=args.target)
        print(f"\n🖼️ Rendered {len(slides)} PNG still(s) into: {stills_dir}")
        open_target = stills_dir
    else:
        out_mp4 = out_dir / f"preview_{args.target}.mp4"
        res = await render_video_edition_async(
            data=data,
            out_mp4=out_mp4,
            stills_dir=stills_dir,
            target=args.target,
            silent_audio=not args.no_audio,
            audio_path=args.audio,
            audio_volume=args.audio_volume,
        )
        size_mb = res.file_size_bytes / (1024 * 1024)
        print(f"\n🎬 Rendered MP4: {res.out_mp4} ({len(res.slide_names)} slides, {res.duration_seconds:.1f}s, {size_mb:.2f} MB)")
        if res.audio_track:
            print(f"🎵 Audio Track: {res.audio_track} (vol={args.audio_volume:.2f})")
        elif not args.no_audio:
            print("⚠️ Audio Track: silent fallback (place MP3 into pipeline/video/assets/audio/ to mix music)")
        print(f"🖼️ Stills saved: {stills_dir}")
        open_target = res.out_mp4

    credit_arg = "" if (args.no_audio and not args.audio) else None
    caption = build_caption_for_platform(args.target, export, music_credit=credit_arg)
    cap_path = out_dir / f"caption_{args.target}.txt"
    cap_path.write_text(caption + "\n", encoding="utf-8")
    print(f"📝 Caption saved: {cap_path} ({len(caption)} chars)\n")
    print(f"--- {args.target.upper()} CAPTION PREVIEW ---")
    print(caption)

    if args.open:
        opener = shutil.which("xdg-open") or shutil.which("open")
        if opener:
            subprocess.Popen([opener, str(open_target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    parser = argparse.ArgumentParser(
        description="Quickly preview ONR weekly video slides, MP4, and caption without hunting for edition IDs."
    )
    src = parser.add_mutually_exclusive_group()
    src.add_argument("--latest", action="store_true", help="Reuse the most recent saved edition in SOCIAL_VIDEOS_DIR.")
    src.add_argument("--edition", type=str, default=None, help="Use a specific saved edition ID (e.g. 2026-12-15).")
    src.add_argument("--sample", action="store_true", help="Use the built-in realistic 5-paper sample fixture.")
    parser.add_argument("--days", type=int, default=None, help="Rolling window width in days from local onr.db (e.g. 7).")
    parser.add_argument("--min-age", type=int, default=None, help="Minimum paper age in days from local onr.db (e.g. 7 for T-14..T-7).")
    parser.add_argument("--limit", type=int, default=5, help="Max papers to feature (default: 5).")
    parser.add_argument("--target", default="linkedin", choices=sorted(FORMATS.keys()), help="Video format target.")
    parser.add_argument("--stills-only", action="store_true", help="Only render PNG stills (skips FFmpeg stitching).")
    parser.add_argument("--audio", default=None, help="Optional audio file path (auto-discovers pipeline/video/assets/audio/ by default).")
    parser.add_argument("--audio-volume", type=float, default=config.SOCIAL_VIDEO_AUDIO_VOLUME, help="Background music volume multiplier.")
    parser.add_argument("--no-audio", action="store_true", help="Omit audio stream entirely.")
    parser.add_argument("--out-dir", default="tmp/weekly_preview", help="Output scratch directory (default: tmp/weekly_preview).")
    parser.add_argument("--open", action="store_true", help="Open rendered video (or stills folder) via xdg-open/open.")
    args = parser.parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
