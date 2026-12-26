from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import discord
import pytest

import config
from cogs.social_publishing import (
    SocialPublishingCog,
    SocialReviewButton,
    _build_starter_content,
    _build_video_alt_text,
    build_review_embed,
    post_review_card,
    social_editions_store,
)
from models.onr import WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from models.social import (
    MissionBoardIssueItem,
    MissionBoardWindow,
    PlatformPublishState,
    VideoRenderResult,
    WeeklyMissionBoardExport,
    WeeklyVideoEdition,
)
from pipeline.mission_board.collector import (
    RepoIssuesBundle,
    clean_issue_summary,
    load_mission_board_projects,
    score_and_select_issues,
)
from pipeline.mission_board.weekly_digest import (
    collect_recent_mission_board_history,
    get_mission_board_edition_bounds,
)
from pipeline.video import renderer
from pipeline.video.caption import (
    BLUESKY_POST_MAX_CHARS,
    LINKEDIN_MAX_CHARS,
    YOUTUBE_MAX_CHARS,
    build_caption_for_platform,
    build_youtube_comment_for_export,
)
from pipeline.video.formats import get_format
from pipeline.video.slides_common import fmt_relative_age, load_theme
from services.bluesky import parse_bluesky_thread
from services.youtube import MISSION_BOARD_SHORTS_TAGS, parse_youtube_caption


def _make_raw_issue(
    number: int,
    title: str,
    *,
    now: datetime,
    age_days: int = 5,
    updated_days: int | None = None,
    labels: list[str] | None = None,
    body: str = "We need a clean, well-tested implementation with unit tests and brief documentation updates to help new contributors get started.",
    assignees: list[dict] | None = None,
    comments: int = 1,
    locked: bool = False,
    is_pr: bool = False,
    repo: str = "org/repo",
) -> dict:
    created = (now - timedelta(days=age_days)).isoformat()
    updated = (now - timedelta(days=(age_days if updated_days is None else updated_days))).isoformat()
    raw = {
        "number": number,
        "title": title,
        "body": body,
        "html_url": f"https://github.com/{repo}/issues/{number}",
        "labels": [{"name": lbl} for lbl in (labels or [])],
        "created_at": created,
        "updated_at": updated,
        "comments": comments,
        "assignees": assignees or [],
        "locked": locked,
    }
    if is_pr:
        raw["pull_request"] = {"url": f"https://api.github.com/repos/{repo}/pulls/{number}"}
    return raw


def _make_bundle(
    repo: str,
    name: str,
    issues: list[dict],
    *,
    now: datetime,
    pushed_days_ago: int = 10,
    is_collab_network: bool = True,
    is_mission_board: bool = True,
    family: str | None = None,
    archived: bool = False,
    language: str | None = "Python",
) -> RepoIssuesBundle:
    fam = family or ("nir" if repo.lower().startswith("neuromorphs/nir") else repo.lower())
    return RepoIssuesBundle(
        project={
            "name": name,
            "slug": name.lower().replace(" ", "-"),
            "repo": repo,
            "description": f"{name} open-source neuromorphic toolkit.",
            "project_url": "https://open-neuromorphic.org/neuromorphic-computing/software/",
            "is_collab_network": is_collab_network,
            "is_mission_board": is_mission_board,
            "family": fam,
        },
        repo_language=language,
        repo_description=f"{name} repo description",
        repo_pushed_at=(now - timedelta(days=pushed_days_ago)).isoformat(),
        archived=archived,
        issues=issues,
    )


def _sample_mb_export(items: list[MissionBoardIssueItem] | None = None) -> WeeklyMissionBoardExport:
    now = datetime(2026, 12, 24, 21, 0, tzinfo=timezone.utc)
    if items is None:
        items = [
            MissionBoardIssueItem(
                rank=1,
                item_id="genn-team/genn#752",
                project_name="GeNN",
                project_slug="genn",
                project_description="GPU-accelerated simulator for large-scale SNNs.",
                repo="genn-team/genn",
                repo_language="C++",
                is_collab_network=True,
                is_mission_board=True,
                number=752,
                title="Include <problematic> code & snippets in ErrorHandler reports",
                summary="Attach the offending snippet to ErrorHandler reports so custom neuron models are easier to debug.",
                url="https://github.com/genn-team/genn/issues/752",
                labels=["good first issue", "enhancement"],
                display_tags=["good first issue", "enhancement"],
                has_good_first_issue=True,
                created_at=(now - timedelta(days=6)).isoformat(),
                updated_at=(now - timedelta(days=2)).isoformat(),
                comments_count=2,
                assignee_count=0,
                priority_tier="good_first_issue",
                priority_badge="Good First Issue",
                score=112.0,
                selection_reason="good first issue, created this week, unassigned",
            ),
            MissionBoardIssueItem(
                rank=2,
                item_id="neuromorphs/NIR#136",
                project_name="NIR",
                project_slug="neuromorphic-intermediate-representation",
                project_description="Neuromorphic Intermediate Representation standard.",
                repo="neuromorphs/NIR",
                repo_language="Python",
                is_collab_network=True,
                is_mission_board=True,
                number=136,
                title="Add an opset version to Python objects",
                summary="Expose an opset version attribute on NIR nodes to keep serialization compatible.",
                url="https://github.com/neuromorphs/NIR/issues/136",
                labels=["good first issue", "help wanted"],
                display_tags=["good first issue", "help wanted"],
                has_good_first_issue=True,
                has_help_wanted=True,
                created_at=(now - timedelta(days=25)).isoformat(),
                updated_at=(now - timedelta(days=4)).isoformat(),
                comments_count=1,
                assignee_count=0,
                priority_tier="good_first_and_help_wanted",
                priority_badge="Good First + Help",
                score=108.0,
                selection_reason="good first issue + help wanted, unassigned",
            ),
        ]
    return WeeklyMissionBoardExport(
        series="mission_board",
        note="Test export",
        generated_at=now.isoformat(),
        window=MissionBoardWindow(
            days=7,
            start_utc=(now - timedelta(days=7)).isoformat(),
            end_utc=now.isoformat(),
        ),
        mission_board_url=config.MISSION_BOARD_URL,
        total_projects_scanned=13,
        total_candidates_evaluated=len(items),
        limit=5,
        items=items,
    )


def _make_interaction(is_admin: bool = True) -> MagicMock:
    inter = MagicMock()
    member = MagicMock(spec=discord.Member)
    member.guild_permissions.administrator = is_admin
    member.roles = []
    member.mention = "<@1>"
    inter.user = member
    inter.guild = MagicMock(spec=discord.Guild)
    inter.message = MagicMock()
    inter.message.edit = AsyncMock()
    inter.response.defer = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.send_modal = AsyncMock()
    inter.followup.send = AsyncMock()
    return inter


def test_load_mission_board_projects_unions_community_and_supporters(tmp_path):
    (tmp_path / "data").mkdir(parents=True)
    (tmp_path / "data" / "community_projects.toml").write_text(
        '[[projects]]\nname = "NIR"\nslug = "nir"\n\n'
        '[[projects]]\nname = "NIRViz"\ndescription = "No repo"\n\n'
        '[[projects]]\nname = "ONM Website"\nrepo = "open-neuromorphic/open-neuromorphic.github.io"\n',
        encoding="utf-8",
    )
    (tmp_path / "data" / "supporters.toml").write_text(
        '[[foundational]]\nslug = "aestream"\n\n'
        '[[foundational]]\nslug = "nir"\nhero_display = { slug = "nirtorch", name = "NIRTorch" }\n\n'
        '[[foundational]]\norg_slug = "uc-santa-cruz"\n',
        encoding="utf-8",
    )
    for slug, title, repo in (
        ("nir", "NIR", "https://github.com/neuromorphs/NIR"),
        ("nirtorch", "NIRTorch", "https://github.com/neuromorphs/NIRTorch"),
        ("aestream", "AEStream", "https://github.com/aestream/aestream"),
    ):
        sw_dir = tmp_path / "content" / "neuromorphic-computing" / "software" / "data-tools" / slug
        sw_dir.mkdir(parents=True)
        (sw_dir / "index.md").write_text(
            f'---\ntitle: "{title}"\ndescription: >-\n  {title} folded\n  desc line\nsource_code: "{repo}"\n---\n',
            encoding="utf-8",
        )

    projects = load_mission_board_projects(website_dir=tmp_path)
    by_repo = {p["repo"].lower(): p for p in projects}
    assert set(by_repo.keys()) == {
        "neuromorphs/nir",
        "neuromorphs/nirtorch",
        "aestream/aestream",
        "open-neuromorphic/open-neuromorphic.github.io",
    }
    assert by_repo["neuromorphs/nir"]["is_collab_network"] is True
    assert by_repo["neuromorphs/nir"]["description"] == "NIR folded desc line"
    assert by_repo["neuromorphs/nir"]["is_mission_board"] is True
    assert by_repo["neuromorphs/nir"]["family"] == "nir"
    assert by_repo["neuromorphs/nirtorch"]["family"] == "nir"
    assert by_repo["aestream/aestream"]["is_collab_network"] is True
    assert by_repo["aestream/aestream"]["is_mission_board"] is False
    assert by_repo["open-neuromorphic/open-neuromorphic.github.io"]["is_collab_network"] is False


def test_clean_issue_summary_strips_markdown_html_and_falls_back():
    raw = (
        "<!-- template comment -->\n"
        "### Describe the bug\n"
        "```python\nprint('secret stack trace')\n```\n"
        "- [x] Checked docs\n"
        "When exporting a [graph](https://example.com) with <b>AvgPool2d</b> and ``GeNN::ErrorHandler``, reloading fails unexpectedly.\n"
        "![screenshot](https://example.com/img.png)\n"
    )
    cleaned = clean_issue_summary(raw, fallback="Fallback text", max_chars=240)
    assert "secret stack trace" not in cleaned
    assert "template comment" not in cleaned
    assert "Describe the bug" not in cleaned
    assert "<b>" not in cleaned
    assert "`" not in cleaned
    assert "GeNN::ErrorHandler" in cleaned
    assert "screenshot" not in cleaned
    assert "graph" in cleaned and "https://example.com" not in cleaned
    assert "AvgPool2d" in cleaned

    assert clean_issue_summary("too short", fallback="A solid project fallback description.") == (
        "A solid project fallback description."
    )


def test_score_and_select_filters_prioritizes_diversifies_and_rotates():
    now = datetime(2026, 12, 24, 21, 0, tzinfo=timezone.utc)
    bundles = [
        _make_bundle(
            "genn-team/genn",
            "GeNN",
            [
                _make_raw_issue(1, "GFI+HW fresh issue", now=now, age_days=4, labels=["good first issue", "help wanted"], repo="genn-team/genn"),
                _make_raw_issue(2, "Second GeNN GFI", now=now, age_days=3, labels=["good first issue"], repo="genn-team/genn"),
                _make_raw_issue(3, "Pull request disguised", now=now, age_days=1, labels=["good first issue"], is_pr=True, repo="genn-team/genn"),
                _make_raw_issue(4, "Locked issue", now=now, age_days=1, labels=["good first issue"], locked=True, repo="genn-team/genn"),
                _make_raw_issue(5, "Wontfix issue", now=now, age_days=1, labels=["good first issue", "wontfix"], repo="genn-team/genn"),
                _make_raw_issue(6, "Security incident: malicious installer", now=now, age_days=1, labels=["help wanted"], repo="genn-team/genn"),
            ],
            now=now,
        ),
        _make_bundle(
            "neuromorphs/NIR",
            "NIR",
            [
                _make_raw_issue(10, "NIR GFI issue", now=now, age_days=12, labels=["good-first-issue"], repo="neuromorphs/NIR"),
            ],
            now=now,
        ),
        _make_bundle(
            "neuromorphs/NIRTorch",
            "NIRTorch",
            [
                _make_raw_issue(20, "NIRTorch GFI+HW issue", now=now, age_days=10, labels=["good first issue", "help wanted"], repo="neuromorphs/NIRTorch"),
            ],
            now=now,
        ),
        _make_bundle(
            "brian-team/brian2",
            "Brian",
            [
                _make_raw_issue(30, "Fresh unassigned bug", now=now, age_days=2, labels=["bug"], repo="brian-team/brian2"),
                _make_raw_issue(31, "Assigned bug", now=now, age_days=1, labels=["good first issue"], assignees=[{"login": "dev"}], repo="brian-team/brian2"),
            ],
            now=now,
        ),
        _make_bundle(
            "old-team/dormant",
            "Dormant",
            [
                _make_raw_issue(40, "Ancient 2019 help wanted", now=now, age_days=2500, updated_days=2000, labels=["help wanted"], repo="old-team/dormant"),
            ],
            now=now,
            pushed_days_ago=1500,
            is_collab_network=False,
        ),
        _make_bundle(
            "aestream/faery",
            "Faery",
            [
                _make_raw_issue(50, "Cooldown-excluded issue", now=now, age_days=5, labels=["good first issue", "help wanted"], repo="aestream/faery"),
                _make_raw_issue(51, "Fresh Faery help wanted", now=now, age_days=8, labels=["help wanted"], repo="aestream/faery"),
            ],
            now=now,
        ),
        _make_bundle(
            "archived/repo",
            "Archived",
            [
                _make_raw_issue(60, "Archived GFI", now=now, age_days=2, labels=["good first issue"], repo="archived/repo"),
            ],
            now=now,
            archived=True,
        ),
    ]

    selected, total_eval = score_and_select_issues(
        bundles,
        limit=5,
        now=now,
        hard_exclude_item_ids={"aestream/faery#50"},
        repo_recency_map={"genn-team/genn": 1},
    )

    ids = [it.item_id for it in selected]
    assert len(selected) == 5
    assert total_eval >= 7
    # Excluded items never appear in top 5 when enough eligible alternatives exist
    for forbidden in (
        "genn-team/genn#3",
        "genn-team/genn#4",
        "genn-team/genn#5",
        "genn-team/genn#6",
        "archived/repo#60",
        "aestream/faery#50",
    ):
        assert forbidden not in ids
    # Only one NIR-family repo selected in pass 1 (NIRTorch outranks NIR due to GFI+HW)
    assert "neuromorphs/NIRTorch#20" in ids
    assert "neuromorphs/NIR#10" not in ids
    # Ranks are sequential 1..5
    assert [it.rank for it in selected] == [1, 2, 3, 4, 5]
    # Dormant 2019 issue loses to fresh active issues
    assert "old-team/dormant#40" not in ids[:4]


def test_mission_board_slide_templates_all_platforms_and_empty_state():
    export = _sample_mb_export()
    theme = load_theme()
    for target, expected_dims, expected_dur in (
        ("linkedin", (1080, 1350), 50.0),
        ("youtube", (1080, 1920), 50.0),
        ("bluesky", (1080, 1350), 50.0),
    ):
        fmt = get_format(target, series="mission_board")
        assert (fmt.WIDTH, fmt.HEIGHT) == expected_dims
        durs = [fmt.DUR["intro"]] + [fmt.DUR["entry"]] * 5 + [fmt.DUR["cta"]]
        assert renderer.compute_total_duration(durs, xfade_s=0.50) == pytest.approx(expected_dur)

        slides = fmt.build_slides(export.model_dump(), theme, discord_url="https://discord.gg/test")
        assert [stem for stem, _, _ in slides] == ["00_intro", "01_issue", "02_issue", "99_cta"]
        # HTML escaping protects against angle brackets in issue titles
        assert "&lt;problematic&gt;" in slides[1][1]
        assert "<problematic>" not in slides[1][1]
        assert "GeNN" in slides[0][1]
        assert "Ecosystem Pulse" in slides[0][1]
        assert "Collab Network" in slides[0][1]
        assert "Mission Board" in slides[3][1]
        assert "Signal-boosting open" in slides[3][1]
        assert "Highlight Your Project" in slides[3][1]
        assert "Collaboration Network" in slides[3][1]

        # Empty state renders gracefully
        empty_exp = _sample_mb_export(items=[])
        empty_slides = fmt.build_slides(empty_exp.model_dump(), theme, discord_url="https://discord.gg/test")
        assert [stem for stem, _, _ in empty_slides] == ["00_intro", "99_cta"]

    assert fmt_relative_age("2026-12-24T20:00:00+00:00", "2026-12-24T21:00:00+00:00") == "Today"
    assert fmt_relative_age("2026-12-21T21:00:00+00:00", "2026-12-24T21:00:00+00:00") == "3d ago"


def test_mission_board_captions_respect_platform_limits_and_preserve_urls():
    export = _sample_mb_export()

    li = build_caption_for_platform("linkedin", export)
    assert len(li) <= LINKEDIN_MAX_CHARS
    assert "https://github.com/genn-team/genn/issues/752" in li
    assert config.MISSION_BOARD_URL in li
    assert "good first issue" in li.lower()
    assert "https://open-neuromorphic.org/supporters/" in li
    assert "🌟 Good First Issue" in li
    assert "Good First Issue · good first issue" not in li
    assert "Good First + Help · good first issue" not in li
    assert "Look for the 🌟 `Good First Issue` and 🤝 `Help Wanted` highlights below!" in li

    # When no items are tagged GFI/HW, intro prose points readers to the Mission Board instead
    untagged_item = export.items[0].model_copy(
        update={
            "has_good_first_issue": False,
            "has_help_wanted": False,
            "display_tags": ["bug"],
            "priority_tier": "new_issue",
            "priority_badge": "Active This Week",
        }
    )
    li_untagged = build_caption_for_platform("linkedin", _sample_mb_export(items=[untagged_item]))
    assert "Look for the 🌟 `Good First Issue` and 🤝 `Help Wanted` highlights below!" not in li_untagged
    assert "Browse `good first issue` and `help wanted` tags on our Mission Board!" in li_untagged

    yt = build_caption_for_platform("youtube", export)
    assert len(yt) <= YOUTUBE_MAX_CHARS
    yt_title, yt_desc = parse_youtube_caption(yt, fallback_title="fallback")
    assert len(yt_title) <= 100 and "#Shorts" in yt_title
    assert "https://open-neuromorphic.org/supporters/" in yt_desc
    assert config.MISSION_BOARD_URL in yt_desc

    bsky = build_caption_for_platform("bluesky", export)
    posts = parse_bluesky_thread(bsky)
    assert len(posts) == 4  # root + 2 issues + CTA
    assert all(len(p) <= BLUESKY_POST_MAX_CHARS for p in posts)
    assert "https://github.com/genn-team/genn/issues/752" in posts[1]
    assert "https://github.com/neuromorphs/NIR/issues/136" in posts[2]
    assert config.MISSION_BOARD_URL in posts[3]

    # Long issue title must never truncate the URL on Bluesky
    long_item = export.items[0].model_copy(update={"title": "Implement " + "superlongword " * 30})
    bsky_long = build_caption_for_platform("bluesky", _sample_mb_export(items=[long_item]))
    long_posts = parse_bluesky_thread(bsky_long)
    assert all(len(p) <= BLUESKY_POST_MAX_CHARS for p in long_posts)
    assert long_item.url in long_posts[1]

    comment = build_youtube_comment_for_export(export)
    assert config.MISSION_BOARD_URL in comment and "good first issue" in comment
    assert "https://open-neuromorphic.org/supporters/" in comment


def test_social_publishing_cog_mission_board_series_and_backwards_compat(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "SOCIAL_VIDEOS_DIR", str(tmp_path / "artifacts" / "social_videos"))
    monkeypatch.setattr(config, "DISCORD_GUILD_ID", 999)
    monkeypatch.setattr(config, "YOUTUBE_TOKEN_FILE", str(tmp_path / "token_youtube.json"))
    Path(config.YOUTUBE_TOKEN_FILE).write_text("{}", encoding="utf-8")

    # Backwards-compat: research edition JSON without `series` defaults to "research"
    legacy_json = (
        '{"edition_id":"2026-12-15","created_at":"2026-12-15T21:00:00+00:00",'
        '"overall_status":"data_ready","top5_export_path":"/tmp/x.json","featured_arxiv_ids":["2612.1"],"platforms":{}}'
    )
    legacy_ed = WeeklyVideoEdition.model_validate_json(legacy_json)
    assert legacy_ed.series == "research" and legacy_ed.featured_item_ids == []

    # Button regex matches mission-YYYY-MM-DD custom IDs
    match = SocialReviewButton.__discord_ui_compiled_template__.fullmatch("sp:approve:mission-2026-12-24:youtube")
    assert match is not None and match.group("ed") == "mission-2026-12-24"

    # Persist mission board edition & verify history cooldown helper
    export = _sample_mb_export()
    exp_path = tmp_path / "artifacts" / "social_videos" / "mission-2026-12-17" / "mission_board_export.json"
    exp_path.parent.mkdir(parents=True, exist_ok=True)
    exp_path.write_text(export.model_dump_json(indent=2), encoding="utf-8")
    ed_old = WeeklyVideoEdition(
        edition_id="mission-2026-12-17",
        created_at="2026-12-17T21:00:00+00:00",
        series="mission_board",
        overall_status="published",
        top5_export_path=str(exp_path),
        featured_item_ids=["genn-team/genn#752", "neuromorphs/NIR#136"],
        platforms={},
    )
    social_editions_store.put("mission-2026-12-17", ed_old)
    excl, recency = collect_recent_mission_board_history("mission-2026-12-24")
    assert "genn-team/genn#752" in excl and recency["genn-team/genn"] == 1

    # Current edition review & YouTube approve uses MISSION_BOARD_SHORTS_TAGS
    mp4 = tmp_path / "mission-2026-12-24_youtube.mp4"
    mp4.write_bytes(b"MP4")
    ed_cur = WeeklyVideoEdition(
        edition_id="mission-2026-12-24",
        created_at="2026-12-24T21:00:00+00:00",
        series="mission_board",
        overall_status="pending_approval",
        top5_export_path=str(exp_path),
        featured_item_ids=["genn-team/genn#752", "neuromorphs/NIR#136"],
        platforms={
            "youtube": PlatformPublishState(
                status="pending_approval",
                rendered_mp4_path=str(mp4),
                caption_text=build_caption_for_platform("youtube", export),
            )
        },
    )
    social_editions_store.put("mission-2026-12-24", ed_cur)

    assert "Mission Board" in _build_starter_content(ed_cur, "youtube", export=export)
    assert "Mission Board" in build_review_embed(ed_cur, "youtube", export=export).title
    assert "GeNN" in _build_video_alt_text(ed_cur, export)

    btn = SocialReviewButton("approve", "mission-2026-12-24", "youtube", "Approve", discord.ButtonStyle.success)
    admin_inter = _make_interaction(is_admin=True)
    with patch("cogs.social_publishing.publish_youtube_short", AsyncMock(return_value=("vid123", "https://youtube.com/shorts/vid123"))) as mock_yt, \
         patch("cogs.social_publishing.post_youtube_comment", AsyncMock(return_value=(True, "ok"))) as mock_comm:
        asyncio.run(btn.callback(admin_inter))

    assert mock_yt.await_args.kwargs["tags"] == MISSION_BOARD_SHORTS_TAGS
    assert config.MISSION_BOARD_URL in mock_comm.await_args.args[1]

    # Scheduled hook runs Thursday after schedule time and catches up Friday, skips Tuesday
    la = ZoneInfo("America/Los_Angeles")
    bot = MagicMock()
    with patch("discord.ext.tasks.Loop.start"):
        cog = SocialPublishingCog(bot)

    monkeypatch.setattr(config, "MISSION_BOARD_SCHEDULE_WEEKDAY", 3)
    monkeypatch.setattr(config, "MISSION_BOARD_SCHEDULE_TIME", "05:00")
    monkeypatch.setattr(config, "MISSION_BOARD_SCHEDULE_TIMEZONE", "America/Los_Angeles")
    with patch("cogs.social_publishing.ensure_weekly_mission_board_edition", AsyncMock()) as mock_q:
        # Tuesday -> skip
        asyncio.run(cog._maybe_queue_mission_board_edition(now=datetime(2026, 12, 29, 14, 0, tzinfo=la)))
        mock_q.assert_not_awaited()
        # Thursday before 05:00 -> skip
        asyncio.run(cog._maybe_queue_mission_board_edition(now=datetime(2026, 12, 31, 4, 45, tzinfo=la)))
        mock_q.assert_not_awaited()
        # Thursday 05:05 -> run
        asyncio.run(cog._maybe_queue_mission_board_edition(now=datetime(2026, 12, 31, 5, 5, tzinfo=la)))
        assert mock_q.await_count == 1
        # Friday catch-up -> run (since mission-2026-12-31 doesn't exist yet)
        asyncio.run(cog._maybe_queue_mission_board_edition(now=datetime(2027, 1, 1, 10, 0, tzinfo=la)))
        assert mock_q.await_count == 2


def test_recency_weighting_prioritizes_fresh_issues_over_stale_tagged_issues():
    now = datetime(2026, 12, 25, 21, 0, tzinfo=timezone.utc)
    bundles = [
        _make_bundle(
            "repo/fresh-gfi",
            "FreshGFI",
            [_make_raw_issue(1, "Fresh GFI this week", now=now, age_days=4, labels=["good first issue"], repo="repo/fresh-gfi")],
            now=now,
        ),
        _make_bundle(
            "repo/fresh-untagged",
            "FreshUntagged",
            [_make_raw_issue(2, "Opened 12 days ago", now=now, age_days=12, labels=["bug"], repo="repo/fresh-untagged")],
            now=now,
        ),
        _make_bundle(
            "repo/stale-gfi-hw",
            "StaleGFIHW",
            [_make_raw_issue(3, "Nine month old GFI+HW", now=now, age_days=270, updated_days=60, labels=["good first issue", "help wanted"], repo="repo/stale-gfi-hw")],
            now=now,
        ),
        _make_bundle(
            "repo/very-old-gfi-hw",
            "VeryOldGFIHW",
            [_make_raw_issue(4, "Two year old GFI+HW", now=now, age_days=750, updated_days=400, labels=["good first issue", "help wanted"], repo="repo/very-old-gfi-hw")],
            now=now,
        ),
    ]
    selected, _ = score_and_select_issues(bundles, limit=5, now=now)
    ids = [it.item_id for it in selected]
    assert ids == [
        "repo/fresh-gfi#1",
        "repo/fresh-untagged#2",
        "repo/stale-gfi-hw#3",
        "repo/very-old-gfi-hw#4",
    ]
    assert selected[0].priority_badge == "Good First Issue"
    assert selected[1].priority_badge == "Recent Activity"


def test_multitrack_audio_registry_selection_rotation_volume_and_credit(tmp_path, monkeypatch):
    import json

    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    synth = audio_dir / "osynthw-synth.mp3"
    rock1 = audio_dir / "nastelbom-rock.mp3"
    rock2 = audio_dir / "alt-rock.mp3"
    for fp in (synth, rock1, rock2):
        fp.write_bytes(b"MP3")

    manifest = {
        "tracks": [
            {
                "id": "synth-1",
                "filename": synth.name,
                "credit": "Music: Synth by Osynthw",
                "series": ["research"],
                "volume": 0.55,
            },
            {
                "id": "rock-1",
                "filename": rock1.name,
                "credit": "Music: Rock by NastelBom",
                "series": ["mission_board"],
                "volume": 0.48,
            },
        ]
    }
    (audio_dir / "tracks.json").write_text(json.dumps(manifest), encoding="utf-8")

    monkeypatch.setattr(
        renderer,
        "asset_path",
        lambda *parts: audio_dir.joinpath(*parts[1:]) if parts and parts[0] == "audio" else tmp_path.joinpath(*parts),
    )
    monkeypatch.setattr(config, "SOCIAL_VIDEO_AUDIO_PATH", None)
    monkeypatch.setattr(config, "MISSION_BOARD_VIDEO_AUDIO_PATH", None)

    r_track = renderer.find_audio_track(series="research")
    mb_track = renderer.find_audio_track(series="mission_board")
    assert r_track == synth.resolve()
    assert mb_track == rock1.resolve()
    assert renderer.resolve_music_credit(r_track) == "Music: Synth by Osynthw"
    assert renderer.resolve_music_credit(mb_track) == "Music: Rock by NastelBom"
    assert renderer.resolve_track_volume(mb_track) == pytest.approx(0.48)
    assert renderer.resolve_track_volume(mb_track, fallback=0.30) == pytest.approx(0.30)
    assert renderer.find_audio_track("rock-1") == rock1.resolve()

    # Deterministic rotation when multiple tracks match a series
    manifest["tracks"].append(
        {
            "id": "rock-2",
            "filename": rock2.name,
            "credit": "Music: Alt Rock",
            "series": ["mission_board"],
            "volume": 0.42,
        }
    )
    (audio_dir / "tracks.json").write_text(json.dumps(manifest), encoding="utf-8")
    picks = {renderer.find_audio_track(series="mission_board", seed=f"mission-2026-12-{d:02d}") for d in range(1, 25)}
    assert picks == {rock1.resolve(), rock2.resolve()}
    same_1 = renderer.find_audio_track(series="mission_board", seed="mission-2026-12-24")
    same_2 = renderer.find_audio_track(series="mission_board", seed="mission-2026-12-24")
    assert same_1 == same_2


def test_real_audio_assets_manifest_tracks_exist():
    tracks = renderer.load_audio_tracks()
    ids = {t["id"] for t in tracks}
    assert "synth-pop-345070" in ids
    assert "rock-music-501706" in ids
    assert renderer.find_audio_track(series="research").name == "osynthw-inspiring-optimistic-80s-synth-pop-345070.mp3"
    assert renderer.find_audio_track(series="mission_board").name == "nastelbom-rock-music-rock-music-501706.mp3"
    assert "NastelBom" in renderer.resolve_music_credit("nastelbom-rock-music-rock-music-501706.mp3")
    assert "Osynthw" in renderer.resolve_music_credit("osynthw-inspiring-optimistic-80s-synth-pop-345070.mp3")


def test_youtube_mission_board_cta_does_not_pitch_untagged_as_beginner():
    export = _sample_mb_export()
    untagged = export.items[0].model_copy(
        update={
            "has_good_first_issue": False,
            "has_help_wanted": False,
            "priority_tier": "new_issue",
            "priority_badge": "Active This Week",
        }
    )
    fmt = get_format("youtube", series="mission_board")
    slides = fmt.build_slides(
        export.model_copy(update={"items": [untagged]}).model_dump(),
        load_theme(),
        discord_url="https://discord.gg/test",
    )
    entry_html = slides[1][1]
    assert "Make your first open-source PR" not in entry_html
    assert "Signal-boosting ONM Collaboration Network" in entry_html
    # Active This Week chip uses crisp cyan-teal (#70dedf) to contrast against warm orange top-right glow
    assert 'style="color:#70dedf;' in entry_html
    assert "Active This Week</span>" in entry_html
    assert 'style="color:#df7847;' not in entry_html

    # When an issue is BOTH starter-tagged AND newly opened, show both chips clearly
    fresh_gfi = export.items[0].model_copy(
        update={
            "has_good_first_issue": True,
            "has_help_wanted": False,
            "is_new": True,
            "priority_tier": "good_first_issue",
            "priority_badge": "Good First Issue",
        }
    )
    gfi_slides = fmt.build_slides(
        export.model_copy(update={"items": [fresh_gfi]}).model_dump(),
        load_theme(),
        discord_url="https://discord.gg/test",
    )
    gfi_html = gfi_slides[1][1]
    assert ">Good First Issue<" in gfi_html or "Good First Issue</span>" in gfi_html
    assert ">New</span>" in gfi_html

