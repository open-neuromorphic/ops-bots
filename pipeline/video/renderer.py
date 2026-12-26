from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

import config
from models.social import VideoRenderResult
from pipeline.video.formats import get_format
from pipeline.video.slides_common import asset_path, load_theme, missing_assets

try:
    from playwright.async_api import async_playwright
except ImportError:  # pragma: no cover
    async_playwright = None

logger = logging.getLogger(__name__)

DEFAULT_FPS = 30
DEFAULT_TRANSITION = "smoothleft"
DEFAULT_XFADE_S = 0.50
DEFAULT_CRF = 18
DEFAULT_AUDIO_VOLUME = 0.55

SUPPORTED_AUDIO_EXTS = (".mp3", ".m4a", ".wav", ".ogg", ".aac", ".flac")
PREFERRED_AUDIO_NAMES = (
    "inspiring-optimistic-80s-synth-pop.mp3",
    "inspiring-optimistic-80s-synth-pop-345070.mp3",
    "osynthw-inspiring-optimistic-80s-synth-pop-345070.mp3",
)

CHROMIUM_CANDIDATES = (
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
)

_render_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
_in_render_lock: ContextVar[bool] = ContextVar("_in_render_lock", default=False)


def get_render_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _render_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _render_locks[loop] = lock
    return lock


@asynccontextmanager
async def _acquire_render_lock():
    if _in_render_lock.get():
        yield
        return
    async with get_render_lock():
        token = _in_render_lock.set(True)
        try:
            yield
        finally:
            _in_render_lock.reset(token)


def find_chromium_executable(explicit_path: str | None = None) -> str | None:
    """Resolves a system Chrome/Chromium executable or None for Playwright's bundled browser."""
    if explicit_path:
        return os.path.expanduser(explicit_path)

    env_path = os.getenv("CHROMIUM_PATH")
    if env_path:
        expanded = os.path.expanduser(env_path.strip())
        if Path(expanded).is_file():
            return expanded
        logger.warning(f"CHROMIUM_PATH='{expanded}' does not exist; falling back to auto-detection.")

    for candidate in CHROMIUM_CANDIDATES:
        if Path(candidate).is_file():
            return candidate

    for binary in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(binary)
        if found:
            return found

    return None


def find_ffmpeg_executable(explicit_path: str | None = None) -> str:
    if explicit_path:
        return os.path.expanduser(explicit_path)

    env_path = os.getenv("FFMPEG_PATH")
    if env_path:
        expanded = os.path.expanduser(env_path.strip())
        if Path(expanded).is_file():
            return expanded

    found = shutil.which("ffmpeg")
    if found:
        return found
    if Path("/usr/bin/ffmpeg").is_file():
        return "/usr/bin/ffmpeg"
    raise FileNotFoundError("ffmpeg executable not found on PATH or at /usr/bin/ffmpeg.")


def load_audio_tracks() -> list[dict[str, Any]]:
    """Loads optional multi-track audio metadata from pipeline/video/assets/audio/tracks.json."""
    manifest_path = asset_path("audio", "tracks.json")
    if not manifest_path.is_file():
        return []
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(f"Failed to parse audio manifest '{manifest_path}': {e}")
        return []
    raw_tracks = payload.get("tracks") if isinstance(payload, dict) else payload
    if not isinstance(raw_tracks, list):
        return []
    return [t for t in raw_tracks if isinstance(t, dict) and t.get("filename")]


def _match_track_entry(track_name_or_path: str | Path | None) -> dict[str, Any] | None:
    if track_name_or_path is None:
        return None
    raw = str(track_name_or_path).strip()
    if not raw:
        return None
    name = Path(raw).name.lower()
    raw_low = raw.lower()
    for entry in load_audio_tracks():
        entry_id = str(entry.get("id") or "").strip().lower()
        entry_file = str(entry.get("filename") or "").strip().lower()
        if raw_low == entry_id or name == entry_file:
            return entry
    return None


def resolve_music_credit(track_name_or_path: str | Path | None, series: str | None = None) -> str:
    """Returns the attribution credit for the selected track, falling back to config default."""
    entry = _match_track_entry(track_name_or_path)
    if entry and entry.get("credit"):
        return str(entry["credit"]).strip()
    if track_name_or_path is not None and series:
        eff_series = series.strip().lower()
        for t in load_audio_tracks():
            tags = [str(s).strip().lower() for s in (t.get("series") or [])]
            if eff_series in tags and t.get("credit"):
                fp = asset_path("audio", str(t["filename"]))
                if fp.name.lower() == Path(str(track_name_or_path)).name.lower():
                    return str(t["credit"]).strip()
    return str(config.SOCIAL_VIDEO_MUSIC_CREDIT).strip()


def resolve_track_volume(track_path: Path | None, fallback: float | None = None) -> float:
    """Returns the track's configured volume from tracks.json, or fallback/config default."""
    if fallback is not None:
        return float(fallback)
    entry = _match_track_entry(track_path)
    if entry is not None and entry.get("volume") is not None:
        try:
            return float(entry["volume"])
        except (TypeError, ValueError):
            pass
    return float(config.SOCIAL_VIDEO_AUDIO_VOLUME)


def find_audio_track(
    explicit_path: str | Path | None = None,
    series: str | None = None,
    seed: str | None = None,
) -> Path | None:
    """Resolves an explicit track/ID, per-series config override, tracks.json match, or first audio file."""
    if explicit_path is not None and str(explicit_path).strip():
        raw = os.path.expanduser(str(explicit_path).strip())
        # Allow selecting by track id from tracks.json
        for entry in load_audio_tracks():
            if str(entry.get("id") or "").strip() == raw:
                id_cand = asset_path("audio", str(entry["filename"]))
                if id_cand.is_file():
                    return id_cand.resolve()
        cand = Path(raw)
        if not cand.is_absolute():
            if cand.is_file():
                return cand.resolve()
            for base in (config.PROJECT_ROOT, asset_path("audio")):
                base_cand = base / cand
                if base_cand.is_file():
                    return base_cand.resolve()
        if not cand.is_file():
            raise FileNotFoundError(f"Audio track not found: {cand}")
        return cand.resolve()

    eff_series = (series or "").strip().lower()
    if eff_series == "mission_board":
        mb_conf = getattr(config, "MISSION_BOARD_VIDEO_AUDIO_PATH", None)
        if mb_conf and str(mb_conf).strip():
            raw_mb = os.path.expanduser(str(mb_conf).strip())
            cand = Path(raw_mb)
            if not cand.is_absolute():
                for base in (config.PROJECT_ROOT, asset_path("audio")):
                    if (base / cand).is_file():
                        return (base / cand).resolve()
            elif cand.is_file():
                return cand.resolve()
            logger.warning(
                f"Configured MISSION_BOARD_VIDEO_AUDIO_PATH '{mb_conf}' not found; falling back to tracks.json."
            )

    if not eff_series or eff_series == "research":
        conf_path = getattr(config, "SOCIAL_VIDEO_AUDIO_PATH", None)
        if conf_path and str(conf_path).strip():
            raw_conf = os.path.expanduser(str(conf_path).strip())
            cand = Path(raw_conf)
            if not cand.is_absolute():
                for base in (config.PROJECT_ROOT, asset_path("audio")):
                    if (base / cand).is_file():
                        return (base / cand).resolve()
            elif cand.is_file():
                return cand.resolve()
            logger.warning(
                f"Configured SOCIAL_VIDEO_AUDIO_PATH '{conf_path}' not found; falling back to assets/audio/."
            )

    audio_dir = asset_path("audio")
    target_series = eff_series or "research"
    if audio_dir.is_dir():
        matched: list[Path] = []
        for entry in load_audio_tracks():
            tags = [str(s).strip().lower() for s in (entry.get("series") or [])]
            if target_series in tags or "all" in tags:
                fp = audio_dir / str(entry["filename"])
                if fp.is_file():
                    matched.append(fp.resolve())
        if len(matched) == 1:
            return matched[0]
        if len(matched) > 1:
            digest = hashlib.sha256((seed or target_series or "default").encode("utf-8")).hexdigest()
            return matched[int(digest, 16) % len(matched)]

        for name in PREFERRED_AUDIO_NAMES:
            preferred = audio_dir / name
            if preferred.is_file():
                return preferred.resolve()
        others = sorted(
            p for p in audio_dir.iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_AUDIO_EXTS
        )
        if others:
            return others[0].resolve()
    return None


def compute_total_duration(durations: list[float], xfade_s: float = DEFAULT_XFADE_S) -> float:
    if not durations:
        return 0.0
    if len(durations) == 1:
        return float(durations[0])
    return max(0.0, sum(float(d) for d in durations) - (len(durations) - 1) * float(xfade_s))


def load_stills_from_dir(
    stills_dir: Path, target: str = "linkedin", series: str = "research"
) -> list[tuple[Path, float]]:
    fmt = get_format(target, series=series)
    pngs = sorted(Path(stills_dir).glob("*.png"))
    if not pngs:
        raise FileNotFoundError(f"No PNG slides found in '{stills_dir}'.")
    return [(p, float(fmt.slide_duration_for(p.stem))) for p in pngs]


def build_ffmpeg_command(
    slides: list[tuple[Path, float]],
    out_mp4: Path,
    fps: int = DEFAULT_FPS,
    transition: str = DEFAULT_TRANSITION,
    xfade_s: float = DEFAULT_XFADE_S,
    silent_audio: bool = True,
    audio_path: Path | None = None,
    audio_volume: float = DEFAULT_AUDIO_VOLUME,
    crf: int = DEFAULT_CRF,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    if not slides:
        raise ValueError("Cannot stitch an empty slide list.")
    if fps <= 0:
        raise ValueError(f"fps must be positive, got {fps}.")
    if xfade_s < 0:
        raise ValueError(f"xfade_s must be non-negative, got {xfade_s}.")

    for path, dur in slides:
        if dur <= 0:
            raise ValueError(f"Slide '{path}' duration must be positive, got {dur}.")
        if len(slides) > 1 and xfade_s > 0 and dur <= xfade_s:
            raise ValueError(f"Slide '{path}' duration ({dur}s) must exceed xfade_s ({xfade_s}s).")

    durations = [float(dur) for _, dur in slides]
    total_dur = compute_total_duration(durations, xfade_s=xfade_s)

    cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    for path, dur in slides:
        cmd.extend(["-loop", "1", "-framerate", str(fps), "-t", f"{dur:.3f}", "-i", str(path)])

    if audio_path is not None:
        cmd.extend(["-vn", "-stream_loop", "-1", "-i", str(audio_path)])
    elif silent_audio:
        cmd.extend([
            "-f", "lavfi", "-t", f"{total_dur:.3f}",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        ])

    filter_parts: list[str] = []
    if len(slides) == 1:
        filter_parts.append(f"[0:v]fps={fps},format=yuv420p,setsar=1[vout]")
    elif xfade_s == 0:
        filter_parts.extend(f"[{i}:v]fps={fps},format=yuv420p,setsar=1[v{i}]" for i in range(len(slides)))
        concat_in = "".join(f"[v{i}]" for i in range(len(slides)))
        filter_parts.append(f"{concat_in}concat=n={len(slides)}:v=1:a=0[vout]")
    else:
        filter_parts.extend(f"[{i}:v]fps={fps},format=yuv420p,setsar=1[v{i}]" for i in range(len(slides)))
        cum_dur = durations[0]
        prev_label = "v0"
        for idx in range(1, len(slides)):
            offset = cum_dur - xfade_s
            out_label = "vout" if idx == len(slides) - 1 else f"xf{idx}"
            filter_parts.append(
                f"[{prev_label}][v{idx}]xfade=transition={transition}:duration={xfade_s:.3f}:offset={offset:.3f}[{out_label}]"
            )
            cum_dur = cum_dur + durations[idx] - xfade_s
            prev_label = out_label

    if audio_path is not None:
        audio_idx = len(slides)
        vol = max(0.0, min(float(audio_volume), 2.0))
        fade_in_d = min(0.50, total_dur * 0.15)
        fade_out_d = min(1.50, total_dur * 0.25)
        fade_out_start = max(0.0, total_dur - fade_out_d)
        filter_parts.append(
            f"[{audio_idx}:a]atrim=0:{total_dur:.3f},asetpts=PTS-STARTPTS,"
            f"aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
            f"volume={vol:.2f},"
            f"afade=t=in:st=0:d={fade_in_d:.3f},"
            f"afade=t=out:st={fade_out_start:.3f}:d={fade_out_d:.3f}[aout]"
        )

    cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", "[vout]"])

    if audio_path is not None:
        cmd.extend(["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-shortest"])
    elif silent_audio:
        cmd.extend(["-map", f"{len(slides)}:a", "-c:a", "aac", "-b:a", "128k", "-shortest"])
    else:
        cmd.append("-an")

    cmd.extend([
        "-c:v", "libx264", "-crf", str(crf), "-preset", "medium",
        "-pix_fmt", "yuv420p", "-r", str(fps), "-movflags", "+faststart",
        str(out_mp4),
    ])
    return cmd


async def render_slides_async(
    data: dict,
    stills_dir: Path,
    target: str = "linkedin",
    discord_url: str | None = None,
    force_rerank: bool = False,
    include_cta: bool = True,
    chromium_path: str | None = None,
    device_scale_factor: int = 1,
    series: str | None = None,
) -> list[tuple[Path, float]]:
    """Renders HTML slide templates to PNG stills via async Playwright."""
    if async_playwright is None:
        raise RuntimeError(
            "Playwright is not installed. Run `pip install playwright` to enable video slide rendering."
        )

    async with _acquire_render_lock():
        eff_series = series or str(data.get("series") or "research")
        fmt = get_format(target, series=eff_series)
        missing = await asyncio.to_thread(missing_assets)
        if missing:
            logger.warning(f"Missing video brand assets ({len(missing)}): {', '.join(missing[:3])}")

        theme = await asyncio.to_thread(load_theme)
        invite_url = (discord_url or config.DISCORD_INVITE_URL).strip()
        specs = fmt.build_slides(
            data, theme, discord_url=invite_url, force_rerank=force_rerank, include_cta=include_cta
        )

        stills_path = Path(stills_dir)
        await asyncio.to_thread(stills_path.mkdir, parents=True, exist_ok=True)

        exe_path = find_chromium_executable(chromium_path)
        launch_kwargs: dict[str, Any] = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        }
        if exe_path:
            launch_kwargs["executable_path"] = exe_path

        rendered: list[tuple[Path, float]] = []
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(**launch_kwargs)
            try:
                context = await browser.new_context(
                    viewport={"width": fmt.WIDTH, "height": fmt.HEIGHT},
                    device_scale_factor=device_scale_factor,
                )
                page = await context.new_page()
                for stem, html_str, duration in specs:
                    tmp_html = stills_path / f"._{stem}.html"
                    out_png = stills_path / f"{stem}.png"
                    await asyncio.to_thread(tmp_html.write_text, html_str, encoding="utf-8")
                    try:
                        await page.goto(tmp_html.resolve().as_uri(), wait_until="load")
                        await page.evaluate("() => (document.fonts ? document.fonts.ready : Promise.resolve())")
                        await page.screenshot(path=str(out_png), type="png", full_page=False)
                    finally:
                        try:
                            await asyncio.to_thread(tmp_html.unlink, missing_ok=True)
                        except OSError:
                            pass
                    rendered.append((out_png, float(duration)))
                await context.close()
            finally:
                await browser.close()

        return rendered


async def stitch_slides_async(
    slides: list[tuple[Path, float]],
    out_mp4: Path,
    fps: int | None = None,
    transition: str | None = None,
    xfade_s: float | None = None,
    silent_audio: bool = True,
    audio_path: str | Path | None = None,
    audio_volume: float | None = None,
    crf: int = DEFAULT_CRF,
    ffmpeg_bin: str | None = None,
    series: str | None = None,
    audio_seed: str | None = None,
) -> Path:
    """Stitches PNG slide stills into an H.264 MP4 with xfade transitions and optional background music."""
    async with _acquire_render_lock():
        eff_fps = config.SOCIAL_VIDEO_FPS if fps is None else fps
        eff_transition = config.SOCIAL_VIDEO_TRANSITION if transition is None else transition
        eff_xfade = config.SOCIAL_VIDEO_XFADE_SECONDS if xfade_s is None else xfade_s
        exe = find_ffmpeg_executable(ffmpeg_bin)

        resolved_audio: Path | None = None
        if silent_audio or audio_path is not None:
            resolved_audio = await asyncio.to_thread(
                find_audio_track, audio_path, series=series, seed=audio_seed
            )
            if resolved_audio is None and silent_audio:
                logger.warning(
                    "No background music file found in pipeline/video/assets/audio/; stitching with silent AAC track."
                )

        eff_vol = await asyncio.to_thread(resolve_track_volume, resolved_audio, audio_volume)

        out_path = Path(out_mp4)
        await asyncio.to_thread(out_path.parent.mkdir, parents=True, exist_ok=True)

        cmd = build_ffmpeg_command(
            slides=slides,
            out_mp4=out_path,
            fps=eff_fps,
            transition=eff_transition,
            xfade_s=eff_xfade,
            silent_audio=silent_audio,
            audio_path=resolved_audio,
            audio_volume=eff_vol,
            crf=crf,
            ffmpeg_bin=exe,
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="ignore").strip()
            try:
                await asyncio.to_thread(out_path.unlink, missing_ok=True)
            except OSError:
                pass
            raise RuntimeError(f"ffmpeg failed (exit {proc.returncode}): {err_msg}")
        return out_path


async def render_video_edition_async(
    data: dict,
    out_mp4: Path,
    stills_dir: Path | None = None,
    target: str = "linkedin",
    discord_url: str | None = None,
    fps: int | None = None,
    transition: str | None = None,
    xfade_s: float | None = None,
    silent_audio: bool = True,
    audio_path: str | Path | None = None,
    audio_volume: float | None = None,
    crf: int = DEFAULT_CRF,
    force_rerank: bool = False,
    include_cta: bool = True,
    chromium_path: str | None = None,
    ffmpeg_bin: str | None = None,
    series: str | None = None,
    audio_seed: str | None = None,
) -> VideoRenderResult:
    """Renders PNG slides and stitches the final MP4 under a single concurrency lock."""
    async with _acquire_render_lock():
        eff_fps = config.SOCIAL_VIDEO_FPS if fps is None else fps
        eff_transition = config.SOCIAL_VIDEO_TRANSITION if transition is None else transition
        eff_xfade = config.SOCIAL_VIDEO_XFADE_SECONDS if xfade_s is None else xfade_s
        eff_series = series or str(data.get("series") or "research")

        resolved_audio: Path | None = None
        if silent_audio or audio_path is not None:
            resolved_audio = await asyncio.to_thread(
                find_audio_track, audio_path, series=eff_series, seed=audio_seed
            )

        out_path = Path(out_mp4)
        await asyncio.to_thread(out_path.parent.mkdir, parents=True, exist_ok=True)

        tmp_stills: Path | None = None
        if stills_dir is not None:
            work_stills = Path(stills_dir)
        else:
            tmp_str = await asyncio.to_thread(
                tempfile.mkdtemp, prefix=".onm_stills_", dir=str(out_path.parent)
            )
            tmp_stills = Path(tmp_str)
            work_stills = tmp_stills

        try:
            slides = await render_slides_async(
                data=data, stills_dir=work_stills, target=target, discord_url=discord_url,
                force_rerank=force_rerank, include_cta=include_cta, chromium_path=chromium_path,
                series=series,
            )
            await stitch_slides_async(
                slides=slides,
                out_mp4=out_path,
                fps=eff_fps,
                transition=eff_transition,
                xfade_s=eff_xfade,
                silent_audio=silent_audio,
                audio_path=resolved_audio,
                audio_volume=audio_volume,
                crf=crf,
                ffmpeg_bin=ffmpeg_bin,
                series=eff_series,
                audio_seed=audio_seed,
            )
            total_dur = compute_total_duration([dur for _, dur in slides], xfade_s=eff_xfade)
            file_size = await asyncio.to_thread(lambda: out_path.stat().st_size if out_path.exists() else 0)
            return VideoRenderResult(
                out_mp4=out_path,
                stills_dir=Path(stills_dir) if stills_dir is not None else None,
                duration_seconds=round(total_dur, 3),
                slide_names=[p.name for p, _ in slides],
                file_size_bytes=file_size,
                audio_track=resolved_audio.name if resolved_audio else None,
            )
        finally:
            if tmp_stills is not None:
                await asyncio.to_thread(shutil.rmtree, tmp_stills, True)
