import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from pydantic import ValidationError

import config
from models.onr import WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from models.social import PlatformPublishState, VideoRenderResult, WeeklyVideoEdition
from pipeline.video.caption import LINKEDIN_MAX_CHARS, build_linkedin_post
from pipeline.video import renderer
from services.arxiv import is_permissive_open_license, verify_open_license


def _sample_export(items: list[WeeklyTopPaperItem] | None = None) -> WeeklyTopPapersExport:
    if items is None:
        items = [
            WeeklyTopPaperItem(
                rank=1,
                arxiv_id="2612.00010",
                title=r"Spiking $x_1$ Vision Transformer",
                authors=["Alice Smith", "Bob Jones"],
                authors_display="Alice Smith, Bob Jones",
                abstract="A fast neuromorphic vision architecture.",
                url="https://arxiv.org/abs/2612.00010",
                pdf_url="https://arxiv.org/pdf/2612.00010",
                published_date="2026-12-03T00:00:00Z",
                license="http://creativecommons.org/licenses/by/4.0/",
                license_display="CC BY",
                onr_tier="Gold",
                poster="auto",
                proposed_at="2026-12-04T21:00:00+00:00",
                status="active",
                message_id=101,
                flame_count=5,
                thread_messages=2,
                participant_count=2,
                engagement_display="🔥 5 Votes | 💬 2 Comments",
            ),
            WeeklyTopPaperItem(
                rank=2,
                arxiv_id="2612.00011",
                title="Event-Based SLAM on Loihi 2",
                authors=["Carol Lee", "Dave Park", "Eve Wu", "Frank Chen", "Grace Kim"],
                authors_display="Carol Lee, et al.",
                abstract="Low-latency neuromorphic localization.",
                url="https://arxiv.org/abs/2612.00011",
                published_date="2026-12-02T00:00:00Z",
                license="http://creativecommons.org/licenses/by-sa/4.0/",
                license_display="CC BY-SA",
                onr_tier="Gold",
                poster="auto",
                proposed_at="2026-12-03T21:00:00+00:00",
                status="expired",
                message_id=102,
                flame_count=0,
                thread_messages=0,
                participant_count=0,
                engagement_display="🔥 0 Votes | 💬 0 Comments",
            ),
        ]
    return WeeklyTopPapersExport(
        note="Test export",
        generated_at="2026-12-15T21:05:00+00:00",
        window=WeeklyWindow(
            days=7,
            min_age_days=7,
            start_utc="2026-12-01T21:30:00+00:00",
            end_utc="2026-12-08T21:30:00+00:00",
        ),
        guild_id=999,
        channel_id=111,
        channel_name="research-feed",
        discussion_channel_name="research",
        discussion_duration_hours=168,
        total_candidates_in_window=len(items),
        limit=5,
        items=items,
    )


def test_is_permissive_open_license_excludes_nc_nd_and_closed():
    assert is_permissive_open_license("http://creativecommons.org/licenses/by/4.0/") is True
    assert is_permissive_open_license("https://creativecommons.org/licenses/by-sa/4.0/") is True
    assert is_permissive_open_license("http://creativecommons.org/publicdomain/zero/1.0/") is True
    assert is_permissive_open_license("MIT") is True
    assert is_permissive_open_license("http://creativecommons.org/licenses/by-nc/4.0/") is False
    assert is_permissive_open_license("http://creativecommons.org/licenses/by-nd/4.0/") is False
    assert is_permissive_open_license("http://creativecommons.org/licenses/by-nc-sa/4.0/") is False
    assert is_permissive_open_license("http://creativecommons.org/licenses/by-nc-nd/4.0/") is False
    assert is_permissive_open_license("http://arxiv.org/licenses/nonexclusive-distrib/1.0/") is False
    assert is_permissive_open_license("unknown") is False
    assert is_permissive_open_license(None, "CC BY-NC") is False


def test_verify_open_license_allows_cc_by_sa_cc0_and_drops_nc_nd():
    assert verify_open_license("http://creativecommons.org/licenses/by/4.0/") is True
    assert verify_open_license("https://creativecommons.org/licenses/by-sa/4.0/") is True
    assert verify_open_license("http://creativecommons.org/publicdomain/zero/1.0/") is True
    assert verify_open_license("http://creativecommons.org/licenses/by-nc/4.0/") is False
    assert verify_open_license("http://creativecommons.org/licenses/by-nd/4.0/") is False
    assert verify_open_license("http://creativecommons.org/licenses/by-nc-sa/4.0/") is False
    assert verify_open_license("http://creativecommons.org/licenses/by-nc-nd/4.0/") is False
    assert verify_open_license("http://arxiv.org/licenses/nonexclusive-distrib/1.0/") is False
    assert verify_open_license("") is False


def test_social_models_serialization_and_state_transitions(tmp_path):
    edition = WeeklyVideoEdition(
        edition_id="2026-12-15",
        created_at="2026-12-15T21:05:00+00:00",
        top5_export_path=str(tmp_path / "top5.json"),
        featured_arxiv_ids=["2612.00010", "2612.00011"],
        platforms={"linkedin": PlatformPublishState()},
    )
    assert edition.overall_status == "data_ready"
    assert edition.platforms["linkedin"].status == "pending_render"

    li = edition.platforms["linkedin"]
    li.status = "pending_approval"
    li.rendered_mp4_path = str(tmp_path / "2026-12-15_linkedin.mp4")
    li.caption_text = "Sample post"
    li.rendered_at = "2026-12-15T21:06:00+00:00"
    edition.overall_status = "pending_approval"

    restored = WeeklyVideoEdition.model_validate_json(edition.model_dump_json(indent=2))
    assert restored.edition_id == "2026-12-15"
    assert restored.overall_status == "pending_approval"
    assert restored.platforms["linkedin"].rendered_mp4_path == li.rendered_mp4_path

    with pytest.raises(ValidationError):
        PlatformPublishState(status="invalid_status")

    res = VideoRenderResult(
        out_mp4=tmp_path / "out.mp4",
        stills_dir=tmp_path / "stills",
        duration_seconds=35.0,
        slide_names=["00_intro.png", "01_paper.png", "99_cta.png"],
        file_size_bytes=123456,
        audio_track="track.mp3",
    )
    rt = VideoRenderResult.model_validate_json(res.model_dump_json())
    assert rt.duration_seconds == 35.0 and rt.audio_track == "track.mp3"


def test_build_linkedin_post_renders_ranked_papers_music_credit_and_preserves_credit_on_long_posts():
    base = _sample_export()
    nc_item = base.items[0].model_copy(
        update={
            "rank": 2,
            "arxiv_id": "2612.00099",
            "title": "Restricted NC Paper",
            "license": "http://creativecommons.org/licenses/by-nc-sa/4.0/",
            "license_display": "CC BY-NC-SA",
            "onr_tier": "Silver",
        }
    )
    sa_item = base.items[1].model_copy(update={"rank": 3})
    export = base.model_copy(update={"items": [base.items[0], nc_item, sa_item]})
    post = build_linkedin_post(export)

    assert "Dec 1 – 8, 2026" in post
    assert "Top 2" in post
    assert "1. Spiking x₁ Vision Transformer" in post
    assert "2. Event-Based SLAM on Loihi 2" in post
    assert "Restricted NC Paper" not in post
    assert "https://arxiv.org/abs/2612.00010" in post
    assert "🔥 5 votes" in post and "💬 2 comments" in post
    assert "0 votes" not in post
    assert "https://discord.gg/Xr5jzTQSpC" in post
    assert "#research-feed" in post and "#research" in post and "7-day" in post
    assert "Osynthw" in post
    assert "https://pixabay.com/music/synthwave-inspiring-optimistic-80s-synth-pop-345070/" in post
    assert len(post) <= LINKEDIN_MAX_CHARS

    silent_post = build_linkedin_post(export, music_credit="")
    assert "pixabay.com" not in silent_post

    long_authors = [f"VeryLongAuthorName{i} Surname{i}" for i in range(12)]
    dense_items = [
        base.items[0].model_copy(
            update={"rank": idx, "arxiv_id": f"2612.0001{idx}", "title": "A" * 240, "authors": long_authors}
        )
        for idx in range(1, 6)
    ]
    dense_post = build_linkedin_post(base.model_copy(update={"items": dense_items}))
    assert len(dense_post) <= LINKEDIN_MAX_CHARS
    assert "https://pixabay.com/music/synthwave-inspiring-optimistic-80s-synth-pop-345070/" in dense_post

    assert "https://discord.gg/custom" in build_linkedin_post(export, discord_url="https://discord.gg/custom")
    empty_post = build_linkedin_post(_sample_export(items=[]))
    assert "Top 5" in empty_post and "https://discord.gg/Xr5jzTQSpC" in empty_post and "Osynthw" in empty_post


def test_find_audio_track_precedence_and_error_handling(tmp_path, monkeypatch):
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    monkeypatch.setattr(renderer, "asset_path", lambda *parts: audio_dir if parts == ("audio",) else tmp_path / Path(*parts))
    monkeypatch.setattr(config, "SOCIAL_VIDEO_AUDIO_PATH", None)

    assert renderer.find_audio_track() is None

    other_mp3 = audio_dir / "custom_synth.mp3"
    other_mp3.write_bytes(b"mp3-other")
    assert renderer.find_audio_track() == other_mp3.resolve()

    pref_mp3 = audio_dir / "inspiring-optimistic-80s-synth-pop-345070.mp3"
    pref_mp3.write_bytes(b"mp3-pref")
    assert renderer.find_audio_track() == pref_mp3.resolve()

    conf_mp3 = tmp_path / "configured.mp3"
    conf_mp3.write_bytes(b"mp3-conf")
    monkeypatch.setattr(config, "SOCIAL_VIDEO_AUDIO_PATH", str(conf_mp3))
    assert renderer.find_audio_track() == conf_mp3.resolve()

    explicit_mp3 = tmp_path / "explicit.mp3"
    explicit_mp3.write_bytes(b"mp3-exp")
    assert renderer.find_audio_track(explicit_mp3) == explicit_mp3.resolve()

    with pytest.raises(FileNotFoundError):
        renderer.find_audio_track(tmp_path / "nonexistent.mp3")


def test_build_ffmpeg_command_silent_no_audio_and_music_track(tmp_path):
    slides = [
        (tmp_path / "00_intro.png", 4.5),
        (tmp_path / "01_paper.png", 5.8),
        (tmp_path / "99_cta.png", 4.5),
    ]
    out_mp4 = tmp_path / "out.mp4"

    assert renderer.compute_total_duration([4.5, 5.8, 4.5], xfade_s=0.50) == pytest.approx(13.8)
    assert renderer.compute_total_duration([4.5, 5.8, 5.8, 5.8, 5.8, 5.8, 4.5], xfade_s=0.50) == pytest.approx(35.0)

    cmd = renderer.build_ffmpeg_command(
        slides=slides, out_mp4=out_mp4, fps=30, transition="smoothleft",
        xfade_s=0.50, silent_audio=True, crf=18, ffmpeg_bin="/usr/bin/ffmpeg",
    )
    assert cmd[0] == "/usr/bin/ffmpeg" and "libx264" in cmd and "+faststart" in cmd and str(out_mp4) == cmd[-1]
    assert "anullsrc=channel_layout=stereo:sample_rate=48000" in cmd
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert "[0:v]fps=30,format=yuv420p,setsar=1[v0]" in fc
    assert "[v0][v1]xfade=transition=smoothleft:duration=0.500:offset=4.000[xf1]" in fc
    assert "[xf1][v2]xfade=transition=smoothleft:duration=0.500:offset=9.300[vout]" in fc

    music_mp3 = tmp_path / "bgm.mp3"
    music_cmd = renderer.build_ffmpeg_command(
        slides=slides, out_mp4=out_mp4, fps=30, transition="smoothleft",
        xfade_s=0.50, silent_audio=True, audio_path=music_mp3, audio_volume=0.55,
        crf=18, ffmpeg_bin="/usr/bin/ffmpeg",
    )
    assert "anullsrc=channel_layout=stereo:sample_rate=48000" not in music_cmd
    assert "-vn" in music_cmd and "-stream_loop" in music_cmd and str(music_mp3) in music_cmd
    assert "[aout]" in music_cmd and "192k" in music_cmd
    m_fc = music_cmd[music_cmd.index("-filter_complex") + 1]
    assert "[3:a]atrim=0:13.800,asetpts=PTS-STARTPTS" in m_fc
    assert "volume=0.55" in m_fc
    assert "afade=t=in:st=0:d=0.500,afade=t=out:st=12.300:d=1.500[aout]" in m_fc

    single_cmd = renderer.build_ffmpeg_command([(tmp_path / "00_intro.png", 4.5)], out_mp4, silent_audio=False)
    assert single_cmd[single_cmd.index("-filter_complex") + 1] == "[0:v]fps=30,format=yuv420p,setsar=1[vout]"
    assert "-an" in single_cmd

    with pytest.raises(ValueError, match="empty"):
        renderer.build_ffmpeg_command([], out_mp4)
    with pytest.raises(ValueError, match="exceed xfade_s"):
        renderer.build_ffmpeg_command([(tmp_path / "a.png", 0.4), (tmp_path / "b.png", 2.0)], out_mp4, xfade_s=0.5)


def test_find_chromium_executable_prefers_env_then_system_paths(tmp_path, monkeypatch):
    env_chrome = tmp_path / "env-chrome"
    env_chrome.write_text("#!/bin/sh\n", encoding="utf-8")
    snap_chrome = tmp_path / "snap-chromium"
    snap_chrome.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setenv("CHROMIUM_PATH", str(env_chrome))
    assert renderer.find_chromium_executable() == str(env_chrome)

    monkeypatch.delenv("CHROMIUM_PATH", raising=False)
    monkeypatch.setattr(renderer, "CHROMIUM_CANDIDATES", (str(tmp_path / "missing"), str(snap_chrome)))
    with patch("pipeline.video.renderer.shutil.which", return_value=None):
        assert renderer.find_chromium_executable() == str(snap_chrome)

    monkeypatch.setattr(renderer, "CHROMIUM_CANDIDATES", (str(tmp_path / "missing"),))
    with patch("pipeline.video.renderer.shutil.which", return_value=None):
        assert renderer.find_chromium_executable() is None


def test_render_slides_async_uses_async_playwright_and_cleans_temp_html(tmp_path):
    export_dict = _sample_export().model_dump()
    stills_dir = tmp_path / "stills"
    visited_urls, evaluated = [], []

    mock_page = MagicMock()
    mock_page.goto = AsyncMock(side_effect=lambda url, wait_until="load": visited_urls.append((url, wait_until)))
    mock_page.evaluate = AsyncMock(side_effect=lambda expr: evaluated.append(expr))
    mock_page.screenshot = AsyncMock(side_effect=lambda path, type="png", full_page=False: Path(path).write_bytes(b"PNG"))

    mock_context = MagicMock(new_page=AsyncMock(return_value=mock_page), close=AsyncMock())
    mock_browser = MagicMock(new_context=AsyncMock(return_value=mock_context), close=AsyncMock())
    mock_pw = MagicMock()
    mock_pw.chromium.launch = AsyncMock(return_value=mock_browser)

    class _FakeAsyncPW:
        async def __aenter__(self):
            return mock_pw
        async def __aexit__(self, exc_type, exc, tb):
            return False

    with patch("pipeline.video.renderer.async_playwright", return_value=_FakeAsyncPW()), \
         patch("pipeline.video.renderer.find_chromium_executable", return_value="/usr/bin/google-chrome"):
        rendered = asyncio.run(renderer.render_slides_async(export_dict, stills_dir, target="linkedin"))

    assert [p.name for p, _ in rendered] == ["00_intro.png", "01_paper.png", "02_paper.png", "99_cta.png"]
    assert [dur for _, dur in rendered] == [6.5, 8.0, 8.0, 6.5]
    assert list(stills_dir.glob("*.html")) == []
    assert all(url.startswith("file://") and wu == "load" for url, wu in visited_urls)
    assert len(evaluated) == 4
    mock_browser.close.assert_awaited_once()


def test_stitch_slides_async_and_error_cleanup(tmp_path):
    slides = [(tmp_path / "00_intro.png", 4.5), (tmp_path / "99_cta.png", 4.5)]
    out_mp4 = tmp_path / "out.mp4"
    bgm = tmp_path / "bgm.mp3"
    bgm.write_bytes(b"MP3")

    ok_proc = MagicMock(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
    with patch("pipeline.video.renderer.find_ffmpeg_executable", return_value="/usr/bin/ffmpeg"), \
         patch("pipeline.video.renderer.find_audio_track", return_value=bgm), \
         patch("pipeline.video.renderer.asyncio.create_subprocess_exec", AsyncMock(return_value=ok_proc)) as mock_exec:
        assert asyncio.run(renderer.stitch_slides_async(slides, out_mp4)) == out_mp4
    assert mock_exec.await_args.args[0] == "/usr/bin/ffmpeg"
    assert str(bgm) in mock_exec.await_args.args

    out_mp4.write_bytes(b"corrupt partial")
    fail_proc = MagicMock(returncode=1, communicate=AsyncMock(return_value=(b"", b"Invalid filtergraph")))
    with patch("pipeline.video.renderer.find_ffmpeg_executable", return_value="/usr/bin/ffmpeg"), \
         patch("pipeline.video.renderer.find_audio_track", return_value=None), \
         patch("pipeline.video.renderer.asyncio.create_subprocess_exec", AsyncMock(return_value=fail_proc)):
        with pytest.raises(RuntimeError, match="Invalid filtergraph"):
            asyncio.run(renderer.stitch_slides_async(slides, out_mp4))
    assert not out_mp4.exists()


def test_render_video_edition_async_end_to_end_and_lock_serialization(tmp_path):
    export_dict = _sample_export().model_dump()
    timeline = []
    bgm = tmp_path / "synth.mp3"
    bgm.write_bytes(b"MP3")

    async def fake_render_slides(data, stills_dir, **kwargs):
        tag = kwargs.get("discord_url") or "run"
        timeline.append(f"start:{tag}")
        await asyncio.sleep(0.03)
        p0, p1 = Path(stills_dir) / "00_intro.png", Path(stills_dir) / "99_cta.png"
        p0.parent.mkdir(parents=True, exist_ok=True)
        p0.write_bytes(b"png0")
        p1.write_bytes(b"png1")
        return [(p0, 4.5), (p1, 4.5)]

    async def fake_stitch(slides, out_mp4, **kwargs):
        out_mp4.write_bytes(b"0" * 2048)
        timeline.append(f"end:{out_mp4.stem}")
        return out_mp4

    async def _run_concurrent():
        with patch("pipeline.video.renderer.render_slides_async", side_effect=fake_render_slides), \
             patch("pipeline.video.renderer.stitch_slides_async", side_effect=fake_stitch), \
             patch("pipeline.video.renderer.find_audio_track", return_value=bgm):
            return await asyncio.gather(
                renderer.render_video_edition_async(export_dict, tmp_path / "a.mp4", discord_url="A"),
                renderer.render_video_edition_async(export_dict, tmp_path / "b.mp4", discord_url="B"),
            )

    r1, _ = asyncio.run(_run_concurrent())
    assert timeline == ["start:A", "end:a", "start:B", "end:b"]
    assert r1.stills_dir is None and r1.duration_seconds == pytest.approx(8.5) and r1.file_size_bytes == 2048
    assert r1.audio_track == "synth.mp3"
    assert not list(tmp_path.glob(".onm_stills_*"))

    kept_stills = tmp_path / "kept_stills"
    with patch("pipeline.video.renderer.render_slides_async", side_effect=fake_render_slides), \
         patch("pipeline.video.renderer.stitch_slides_async", side_effect=fake_stitch), \
         patch("pipeline.video.renderer.find_audio_track", return_value=None):
        r3 = asyncio.run(renderer.render_video_edition_async(export_dict, tmp_path / "kept.mp4", stills_dir=kept_stills))
    assert r3.stills_dir == kept_stills and (kept_stills / "00_intro.png").is_file() and r3.audio_track is None


def test_load_stills_from_dir_and_config_social_defaults(tmp_path):
    stills = tmp_path / "stills"
    stills.mkdir()
    for name in ("00_intro.png", "01_paper.png", "99_cta.png"):
        (stills / name).write_bytes(b"png")

    loaded = renderer.load_stills_from_dir(stills, target="linkedin")
    assert [(p.name, d) for p, d in loaded] == [("00_intro.png", 6.5), ("01_paper.png", 8.0), ("99_cta.png", 6.5)]
    with pytest.raises(FileNotFoundError):
        renderer.load_stills_from_dir(tmp_path / "empty_dir", target="linkedin")

    assert config.SOCIAL_VIDEOS_DIR.endswith("social_videos")
    assert config.DISCORD_INVITE_URL.startswith("https://discord.gg/")
    assert config.SOCIAL_MEDIA_CHANNEL is not None
    assert config.SOCIAL_VIDEO_AUDIO_VOLUME == pytest.approx(0.55)
    assert "pixabay.com/music/" in config.SOCIAL_VIDEO_MUSIC_CREDIT
