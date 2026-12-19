from __future__ import annotations

import asyncio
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
from pipeline.video.slides_common import load_theme, missing_assets

try:
    from playwright.async_api import async_playwright
except ImportError:  # pragma: no cover
    async_playwright = None

logger = logging.getLogger(__name__)

DEFAULT_FPS = 30
DEFAULT_TRANSITION = "smoothleft"
DEFAULT_XFADE_S = 0.50
DEFAULT_CRF = 18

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


def compute_total_duration(durations: list[float], xfade_s: float = DEFAULT_XFADE_S) -> float:
    if not durations:
        return 0.0
    if len(durations) == 1:
        return float(durations[0])
    return max(0.0, sum(float(d) for d in durations) - (len(durations) - 1) * float(xfade_s))


def load_stills_from_dir(stills_dir: Path, target: str = "linkedin") -> list[tuple[Path, float]]:
    fmt = get_format(target)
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

    if silent_audio:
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

    cmd.extend(["-filter_complex", ";".join(filter_parts), "-map", "[vout]"])

    if silent_audio:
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
) -> list[tuple[Path, float]]:
    """Renders HTML slide templates to PNG stills via async Playwright."""
    if async_playwright is None:
        raise RuntimeError(
            "Playwright is not installed. Run `pip install playwright` to enable video slide rendering."
        )

    async with _acquire_render_lock():
        fmt = get_format(target)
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
                    # Navigate via file:// URI in stills_dir so local @font-face woff2 and logo assets load.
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
    crf: int = DEFAULT_CRF,
    ffmpeg_bin: str | None = None,
) -> Path:
    """Stitches PNG slide stills into an H.264 MP4 with xfade transitions via async FFmpeg."""
    async with _acquire_render_lock():
        eff_fps = config.SOCIAL_VIDEO_FPS if fps is None else fps
        eff_transition = config.SOCIAL_VIDEO_TRANSITION if transition is None else transition
        eff_xfade = config.SOCIAL_VIDEO_XFADE_SECONDS if xfade_s is None else xfade_s
        exe = find_ffmpeg_executable(ffmpeg_bin)

        out_path = Path(out_mp4)
        await asyncio.to_thread(out_path.parent.mkdir, parents=True, exist_ok=True)

        cmd = build_ffmpeg_command(
            slides=slides, out_mp4=out_path, fps=eff_fps, transition=eff_transition,
            xfade_s=eff_xfade, silent_audio=silent_audio, crf=crf, ffmpeg_bin=exe,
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
    crf: int = DEFAULT_CRF,
    force_rerank: bool = False,
    include_cta: bool = True,
    chromium_path: str | None = None,
    ffmpeg_bin: str | None = None,
) -> VideoRenderResult:
    """Renders PNG slides and stitches the final MP4 under a single concurrency lock."""
    async with _acquire_render_lock():
        eff_fps = config.SOCIAL_VIDEO_FPS if fps is None else fps
        eff_transition = config.SOCIAL_VIDEO_TRANSITION if transition is None else transition
        eff_xfade = config.SOCIAL_VIDEO_XFADE_SECONDS if xfade_s is None else xfade_s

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
            )
            await stitch_slides_async(
                slides=slides, out_mp4=out_path, fps=eff_fps, transition=eff_transition,
                xfade_s=eff_xfade, silent_audio=silent_audio, crf=crf, ffmpeg_bin=ffmpeg_bin,
            )
            total_dur = compute_total_duration([dur for _, dur in slides], xfade_s=eff_xfade)
            file_size = await asyncio.to_thread(lambda: out_path.stat().st_size if out_path.exists() else 0)
            return VideoRenderResult(
                out_mp4=out_path,
                stills_dir=Path(stills_dir) if stills_dir is not None else None,
                duration_seconds=round(total_dur, 3),
                slide_names=[p.name for p, _ in slides],
                file_size_bytes=file_size,
            )
        finally:
            if tmp_stills is not None:
                await asyncio.to_thread(shutil.rmtree, tmp_stills, True)
