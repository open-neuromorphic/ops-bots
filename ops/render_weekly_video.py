#!/usr/bin/env python3
import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import config
from models.onr import WeeklyTopPapersExport
from pipeline.video.caption import build_caption_for_platform
from pipeline.video.formats import FORMATS
from pipeline.video.renderer import (
    DEFAULT_CRF,
    compute_total_duration,
    find_audio_track,
    load_stills_from_dir,
    render_slides_async,
    render_video_edition_async,
    stitch_slides_async,
)
from pipeline.video.slides_common import missing_assets


async def _run(args: argparse.Namespace) -> None:
    missing = missing_assets()
    if missing and not args.from_stills:
        print("⚠️ Missing brand assets (falling back to system fonts / empty logo):")
        for path in missing:
            print(f"   - {path}")

    silent_audio = not args.no_audio
    if args.from_stills:
        stills_dir = Path(args.from_stills).expanduser().resolve()
        slides = load_stills_from_dir(stills_dir, target=args.target)
        out_mp4 = (
            Path(args.out).expanduser().resolve()
            if args.out
            else stills_dir.parent / f"{stills_dir.name}_{args.target}.mp4"
        )
        print(f"🎬 Stitching {len(slides)} slide(s) from {stills_dir} -> {out_mp4}...")
        resolved_audio = find_audio_track(args.audio) if (silent_audio or args.audio) else None
        await stitch_slides_async(
            slides=slides,
            out_mp4=out_mp4,
            fps=args.fps,
            transition=args.transition,
            xfade_s=args.xfade,
            silent_audio=silent_audio,
            audio_path=resolved_audio,
            audio_volume=args.audio_volume,
            crf=args.crf,
            ffmpeg_bin=args.ffmpeg,
        )
        total_dur = compute_total_duration([d for _, d in slides], xfade_s=args.xfade)
        size_mb = out_mp4.stat().st_size / (1024 * 1024)
        print(f"✅ Rendered MP4: {out_mp4} ({total_dur:.1f}s, {size_mb:.2f} MB)")
        if resolved_audio:
            print(f"   🎵 Audio Track: {resolved_audio.name}")
        elif silent_audio:
            print("   ⚠️ No MP3 found in pipeline/video/assets/audio/ — stitched with silent audio.")
        return

    input_path = Path(args.input_json).expanduser().resolve()
    if not input_path.is_file():
        raise SystemExit(f"❌ Export JSON file not found: {input_path}")

    data = json.loads(input_path.read_text(encoding="utf-8"))

    if args.stills_only:
        stills_dir = (
            Path(args.stills_dir).expanduser().resolve()
            if args.stills_dir
            else input_path.parent / f"{input_path.stem}_stills"
        )
        print(f"🖼️ Rendering {args.target} slides to {stills_dir}...")
        slides = await render_slides_async(
            data=data, stills_dir=stills_dir, target=args.target, discord_url=args.discord_url,
            force_rerank=args.force_rerank, include_cta=not args.no_cta, chromium_path=args.chromium,
        )
        for png_path, dur in slides:
            print(f"   - {png_path.name} ({dur:.1f}s)")
        print(f"✅ Rendered {len(slides)} PNG slide(s) into {stills_dir}")
    else:
        out_mp4 = (
            Path(args.out).expanduser().resolve()
            if args.out
            else input_path.parent / f"{input_path.stem}_{args.target}.mp4"
        )
        stills_dir = Path(args.stills_dir).expanduser().resolve() if args.stills_dir else None
        print(f"🎬 Rendering {args.target} video edition -> {out_mp4}...")
        result = await render_video_edition_async(
            data=data, out_mp4=out_mp4, stills_dir=stills_dir, target=args.target,
            discord_url=args.discord_url, fps=args.fps, transition=args.transition,
            xfade_s=args.xfade, silent_audio=silent_audio, audio_path=args.audio,
            audio_volume=args.audio_volume, crf=args.crf,
            force_rerank=args.force_rerank, include_cta=not args.no_cta,
            chromium_path=args.chromium, ffmpeg_bin=args.ffmpeg,
        )
        size_mb = result.file_size_bytes / (1024 * 1024)
        print(
            f"✅ Rendered MP4: {result.out_mp4} "
            f"({len(result.slide_names)} slides, {result.duration_seconds:.1f}s, {size_mb:.2f} MB)"
        )
        if result.audio_track:
            print(f"   🎵 Audio Track: {result.audio_track}")
        elif silent_audio:
            print("   ⚠️ No MP3 found in pipeline/video/assets/audio/ — stitched with silent audio.")
        if result.stills_dir:
            print(f"   Stills retained in: {result.stills_dir}")

    if args.caption or args.caption_out:
        credit_arg = "" if (args.no_audio and not args.audio) else None
        caption = build_caption_for_platform(
            args.target,
            WeeklyTopPapersExport.model_validate(data),
            discord_url=args.discord_url,
            music_credit=credit_arg,
        )
        if args.caption:
            print(f"\n{caption}\n")
        if args.caption_out:
            cap_path = Path(args.caption_out).expanduser().resolve()
            cap_path.parent.mkdir(parents=True, exist_ok=True)
            cap_path.write_text(caption + "\n", encoding="utf-8")
            print(f"📝 Saved caption to: {cap_path}")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    parser = argparse.ArgumentParser(description="Render ONR weekly top papers slides and MP4 videos.")
    parser.add_argument("input_json", nargs="?", default=None, help="Path to ONR weekly export JSON file.")
    parser.add_argument("--target", default="linkedin", choices=sorted(FORMATS.keys()), help="Video format target.")
    parser.add_argument("-o", "--out", default=None, help="Output MP4 file path.")
    parser.add_argument("--stills-dir", default=None, help="Directory to write/retain PNG stills.")
    parser.add_argument("--stills-only", action="store_true", help="Render PNG stills only without stitching MP4.")
    parser.add_argument("--from-stills", default=None, help="Stitch MP4 from an existing PNG stills directory.")
    parser.add_argument("--caption", action="store_true", help="Print the rendered platform caption.")
    parser.add_argument("--caption-out", default=None, help="Write the rendered platform caption to a text file.")
    parser.add_argument("--discord-url", default=config.DISCORD_INVITE_URL, help="Discord invite URL for CTA.")
    parser.add_argument("--fps", type=int, default=config.SOCIAL_VIDEO_FPS, help="Output video frame rate.")
    parser.add_argument("--transition", default=config.SOCIAL_VIDEO_TRANSITION, help="FFmpeg xfade transition name.")
    parser.add_argument("--xfade", type=float, default=config.SOCIAL_VIDEO_XFADE_SECONDS, help="Crossfade seconds.")
    parser.add_argument("--audio", default=None, help="Optional audio file path (auto-discovers pipeline/video/assets/audio/ by default).")
    parser.add_argument("--audio-volume", type=float, default=config.SOCIAL_VIDEO_AUDIO_VOLUME, help="Background music volume multiplier (default: 0.55).")
    parser.add_argument("--crf", type=int, default=DEFAULT_CRF, help="x264 CRF quality factor (default: 18).")
    parser.add_argument("--no-audio", action="store_true", help="Omit audio stream entirely.")
    parser.add_argument("--no-cta", action="store_true", help="Omit final Discord CTA slide.")
    parser.add_argument("--force-rerank", action="store_true", help="Ignore upstream ranks and re-sort items.")
    parser.add_argument("--chromium", default=None, help="Explicit path to Chrome/Chromium executable.")
    parser.add_argument("--ffmpeg", default=None, help="Explicit path to ffmpeg executable.")
    args = parser.parse_args()

    if args.from_stills and args.stills_only:
        parser.error("--from-stills and --stills-only cannot be used together.")
    if not args.from_stills and not args.input_json:
        parser.error("Provide an input_json path or --from-stills DIR.")

    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
