from __future__ import annotations

from datetime import datetime

import config
from models.onr import WeeklyTopPapersExport
from models.social import WeeklyMissionBoardExport
from pipeline.video.slides_common import (
    TOP_N,
    channel_copy,
    clean,
    fit_authors,
    fmt_window,
    rank_items,
)
from utils.template import render_template

LINKEDIN_MAX_CHARS = 3000
YOUTUBE_MAX_CHARS = 4000
YOUTUBE_TITLE_MAX_CHARS = 100
BLUESKY_POST_MAX_CHARS = 300
BLUESKY_THREAD_MAX_CHARS = 4000
BLUESKY_THREAD_SEP = "\n---\n"


def _clip_youtube_title(window_label: str, item_count: int, limit: int) -> str:
    count = item_count or limit
    win = f" ({window_label})" if window_label else ""
    candidates = [
        f"Top {count} Neuromorphic Papers{win} | Open Neuromorphic #Shorts",
        f"Top {count} Neuromorphic Papers{win} #Shorts",
        f"Top {count} Neuromorphic Papers | Open Neuromorphic #Shorts",
    ]
    for cand in candidates:
        if len(cand) <= YOUTUBE_TITLE_MAX_CHARS:
            return cand
    return candidates[-1][: YOUTUBE_TITLE_MAX_CHARS - 1].rstrip() + "…"


def _clip_text(text: str, max_chars: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 1)].rstrip() + "…"


def _build_template_items(ranked: list[dict], max_chars: int, max_names: int) -> list[dict]:
    return [
        {
            "rank": it["rank"],
            "title": clean(it.get("title")) or "Untitled paper",
            "authors": fit_authors(it, max_chars=max_chars, max_names=max_names) or "Unknown",
            "url": it.get("url") or f"https://arxiv.org/abs/{it.get('arxiv_id', '')}",
            "license_display": it.get("license_display") or "",
            "flame_count": int(it.get("flame_count") or 0),
            "thread_messages": int(it.get("thread_messages") or 0),
        }
        for it in ranked
    ]


def _render_with_length_cap(
    template_name: str,
    ranked: list[dict],
    max_chars: int,
    extra_ctx: dict,
) -> str:
    def _render(auth_chars: int, auth_names: int) -> str:
        return render_template(
            template_name,
            items=_build_template_items(ranked, auth_chars, auth_names),
            **extra_ctx,
        ).strip()

    rendered = _render(180, 10)
    if len(rendered) > max_chars:
        for auth_chars, auth_names in ((110, 5), (65, 3)):
            rendered = _render(auth_chars, auth_names)
            if len(rendered) <= max_chars:
                break

    if len(rendered) > max_chars:
        rendered = rendered[: max_chars - 1].rstrip() + "…"
    return rendered


def build_linkedin_post(
    export: WeeklyTopPapersExport,
    discord_url: str | None = None,
    music_credit: str | None = None,
) -> str:
    """Renders LinkedIn commentary for a WeeklyTopPapersExport via Jinja2."""
    invite_url = (discord_url or config.DISCORD_INVITE_URL).strip()
    credit = (config.SOCIAL_VIDEO_MUSIC_CREDIT if music_credit is None else music_credit).strip()
    raw = export.model_dump() if isinstance(export, WeeklyTopPapersExport) else dict(export)
    limit = int(raw.get("limit") or TOP_N)
    ranked = rank_items(list(raw.get("items") or []), limit=limit)
    feed_chan, disc_chan, disc_duration = channel_copy(raw)

    return _render_with_length_cap(
        "social/linkedin_post.j2",
        ranked,
        LINKEDIN_MAX_CHARS,
        {
            "limit": limit,
            "window_label": fmt_window(raw),
            "feed_channel": feed_chan,
            "discussion_channel": disc_chan,
            "discussion_duration": disc_duration,
            "discord_url": invite_url,
            "music_credit": credit or None,
        },
    )


def build_youtube_post(
    export: WeeklyTopPapersExport,
    discord_url: str | None = None,
    music_credit: str | None = None,
) -> str:
    """Renders a YouTube Shorts Title + Description block for a WeeklyTopPapersExport."""
    invite_url = (discord_url or config.DISCORD_INVITE_URL).strip()
    credit = (config.SOCIAL_VIDEO_MUSIC_CREDIT if music_credit is None else music_credit).strip()
    raw = export.model_dump() if isinstance(export, WeeklyTopPapersExport) else dict(export)
    limit = int(raw.get("limit") or TOP_N)
    ranked = rank_items(list(raw.get("items") or []), limit=limit)
    feed_chan, disc_chan, disc_duration = channel_copy(raw)
    window_label = fmt_window(raw)

    return _render_with_length_cap(
        "social/youtube_post.j2",
        ranked,
        YOUTUBE_MAX_CHARS,
        {
            "video_title": _clip_youtube_title(window_label, len(ranked), limit),
            "limit": limit,
            "window_label": window_label,
            "feed_channel": feed_chan,
            "discussion_channel": disc_chan,
            "discussion_duration": disc_duration,
            "discord_url": invite_url,
            "music_credit": credit or None,
        },
    )


def build_bluesky_post(
    export: WeeklyTopPapersExport,
    discord_url: str | None = None,
    music_credit: str | None = None,
) -> str:
    """Renders a `---`-delimited Bluesky thread where every post fits within 300 chars."""
    invite_url = (discord_url or config.DISCORD_INVITE_URL).strip()
    credit = (config.SOCIAL_VIDEO_MUSIC_CREDIT if music_credit is None else music_credit).strip()
    raw = export.model_dump() if isinstance(export, WeeklyTopPapersExport) else dict(export)
    limit = int(raw.get("limit") or TOP_N)
    ranked = rank_items(list(raw.get("items") or []), limit=limit)
    feed_chan, disc_chan, disc_duration = channel_copy(raw)
    window_label = fmt_window(raw)
    win_part = f" ({window_label})" if window_label else ""

    posts: list[str] = []
    if ranked:
        root = (
            f"🔥 This week's hottest open-access neuromorphic papers{win_part} — voted by the Open Neuromorphic community!\n\n"
            f"Links & Discord voting below 👇🧵\n\n"
            f"#NeuromorphicComputing #OpenScience #SpikingNeuralNetworks"
        )
        posts.append(_clip_text(root, BLUESKY_POST_MAX_CHARS))

        total = len(ranked)
        for it in ranked:
            rank = int(it["rank"])
            title = clean(it.get("title")) or "Untitled paper"
            url = it.get("url") or f"https://arxiv.org/abs/{it.get('arxiv_id', '')}"
            flames = int(it.get("flame_count") or 0)
            msgs = int(it.get("thread_messages") or 0)

            stats_parts = []
            if flames > 0:
                stats_parts.append(f"🔥 {flames} vote{'' if flames == 1 else 's'}")
            if msgs > 0:
                stats_parts.append(f"💬 {msgs} comment{'' if msgs == 1 else 's'}")
            footer = f"{url}" + (f" · {' · '.join(stats_parts)}" if stats_parts else "")

            authors = fit_authors(it, max_chars=75, max_names=3)
            prefix = f"{rank}/{total} "
            overhead = len(prefix) + len(authors) + len(footer) + 2
            max_title = max(40, BLUESKY_POST_MAX_CHARS - overhead)
            clipped_title = _clip_text(title, max_title)
            reply = f"{prefix}{clipped_title}\n{authors}\n{footer}" if authors else f"{prefix}{clipped_title}\n{footer}"
            posts.append(_clip_text(reply, BLUESKY_POST_MAX_CHARS))
    else:
        empty_root = (
            f"🔬 Open Neuromorphic Weekly Research Roundup{win_part}\n\n"
            f"Help vote on next week's Top {limit} open-access neuromorphic papers on Discord: {invite_url}\n\n"
            f"#NeuromorphicComputing #OpenScience #SpikingNeuralNetworks"
        )
        posts.append(_clip_text(empty_root, BLUESKY_POST_MAX_CHARS))

    disc_hint = f" in #{disc_chan}" if disc_chan != feed_chan else ""
    cta = (
        f"👉 Vote on next week's Top {limit} & discuss papers on our Discord: {invite_url}\n"
        f"React 🔥 in #{feed_chan} or start a {disc_duration} thread{disc_hint}!"
    )
    if credit:
        with_credit = f"{cta}\n\n{credit}"
        cta = with_credit if len(with_credit) <= BLUESKY_POST_MAX_CHARS else cta
    posts.append(_clip_text(cta, BLUESKY_POST_MAX_CHARS))

    return BLUESKY_THREAD_SEP.join(posts)


def build_youtube_vote_comment(
    export: WeeklyTopPapersExport | dict | None = None,
    discord_url: str | None = None,
) -> str:
    """Builds the owner's top-level YouTube Shorts comment inviting viewers to vote on Discord."""
    invite_url = (discord_url or config.DISCORD_INVITE_URL).strip()
    raw = (
        export.model_dump()
        if isinstance(export, WeeklyTopPapersExport)
        else (dict(export) if isinstance(export, dict) else {})
    )
    feed_chan, disc_chan, disc_duration = channel_copy(raw)
    disc_suffix = f" in #{disc_chan}" if disc_chan != feed_chan else ""
    return (
        "🔥 Want to vote on next week's Top 5 neuromorphic papers or discuss any of these preprints?\n\n"
        f"Join the Open Neuromorphic Discord: {invite_url}\n"
        f"• React 🔥 in #{feed_chan} on daily open-access arXiv drops\n"
        f"• React 💬 on any paper to open a {disc_duration} discussion thread{disc_suffix}\n\n"
        "Which paper from this week's list are you most excited about? 👇"
    )


def _is_mission_board_export(export: WeeklyTopPapersExport | WeeklyMissionBoardExport | dict | None) -> bool:
    if isinstance(export, WeeklyMissionBoardExport):
        return True
    if isinstance(export, dict) and str(export.get("series") or "").strip() == "mission_board":
        return True
    return False


def _fmt_mb_date_label(raw: dict) -> str:
    ts = (raw.get("window") or {}).get("end_utc") or raw.get("generated_at") or ""
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return f"{dt:%b} {dt.day}, {dt:%Y}"
    except (ValueError, TypeError):
        return ""


def _clip_mb_youtube_title(date_label: str, item_count: int, limit: int) -> str:
    date_part = f" ({date_label})" if date_label else ""
    candidates = [
        f"Active Open-Source Neuromorphic Issues{date_part} | ONM #Shorts",
        f"Open Neuromorphic Ecosystem Pulse{date_part} #Shorts",
        "Open Neuromorphic Ecosystem Pulse #Shorts",
    ]
    for cand in candidates:
        if len(cand) <= YOUTUBE_TITLE_MAX_CHARS:
            return cand
    return candidates[-1][: YOUTUBE_TITLE_MAX_CHARS - 1].rstrip() + "…"


def _build_mb_template_items(items: list[dict], max_title_chars: int = 120) -> list[dict]:
    built: list[dict] = []
    for idx, it in enumerate(items, start=1):
        has_gfi = bool(it.get("has_good_first_issue"))
        has_hw = bool(it.get("has_help_wanted"))
        badge = str(it.get("priority_badge") or "").strip()
        badge_low = badge.lower()
        tags = [str(t).strip() for t in (it.get("display_tags") or []) if t and str(t).strip()]
        extra_tags = [
            tg for tg in tags
            if tg.lower() not in (badge_low, "good first issue", "help wanted")
        ]
        if has_gfi and has_hw:
            badge_parts = ["🌟 Good First Issue", "🤝 Help Wanted"]
        elif has_gfi:
            badge_parts = ["🌟 Good First Issue"] + extra_tags[:1]
        elif has_hw:
            badge_parts = ["🤝 Help Wanted"] + extra_tags[:1]
        else:
            badge_parts = ([badge] if badge else []) + extra_tags[:1]
        built.append({
            "rank": int(it.get("rank") or idx),
            "project_name": clean(it.get("project_name")) or clean(it.get("repo")) or "Project",
            "title": _clip_text(clean(it.get("title")) or "Open issue", max_title_chars),
            "url": str(it.get("url") or "").strip(),
            "badge_suffix": " · ".join(badge_parts[:2]),
        })
    return built


def _has_starter_issues(items: list[dict]) -> bool:
    return any(bool(it.get("has_good_first_issue") or it.get("has_help_wanted")) for it in items)


def _render_mb_with_cap(template_name: str, items: list[dict], max_chars: int, extra_ctx: dict) -> str:
    def _render(title_cap: int) -> str:
        return render_template(
            template_name,
            items=_build_mb_template_items(items, max_title_chars=title_cap),
            **extra_ctx,
        ).strip()

    rendered = _render(140)
    if len(rendered) > max_chars:
        for cap in (95, 65, 45):
            rendered = _render(cap)
            if len(rendered) <= max_chars:
                break
    if len(rendered) > max_chars:
        music_credit = extra_ctx.get("music_credit")
        if music_credit:
            suffix = f"\n\n{music_credit}"
            body_cap = max(0, max_chars - len(suffix) - 1)
            rendered = rendered[:body_cap].rstrip() + "…" + suffix
        else:
            rendered = rendered[: max_chars - 1].rstrip() + "…"
    return rendered


def build_mission_board_linkedin_post(
    export: WeeklyMissionBoardExport | dict,
    discord_url: str | None = None,
    music_credit: str | None = None,
) -> str:
    """Renders LinkedIn commentary for a WeeklyMissionBoardExport via Jinja2."""
    invite_url = (discord_url or config.DISCORD_INVITE_URL).strip()
    credit = (config.SOCIAL_VIDEO_MUSIC_CREDIT if music_credit is None else music_credit).strip()
    raw = export.model_dump() if isinstance(export, WeeklyMissionBoardExport) else dict(export)
    items = list(raw.get("items") or [])[: int(raw.get("limit") or TOP_N)]
    return _render_mb_with_cap(
        "social/mission_board_linkedin_post.j2",
        items,
        LINKEDIN_MAX_CHARS,
        {
            "date_label": _fmt_mb_date_label(raw),
            "mission_board_url": str(raw.get("mission_board_url") or config.MISSION_BOARD_URL).strip(),
            "discord_url": invite_url,
            "music_credit": credit or None,
            "has_starter_issues": _has_starter_issues(items),
        },
    )


def build_mission_board_youtube_post(
    export: WeeklyMissionBoardExport | dict,
    discord_url: str | None = None,
    music_credit: str | None = None,
) -> str:
    """Renders a YouTube Shorts Title + Description block for a WeeklyMissionBoardExport."""
    invite_url = (discord_url or config.DISCORD_INVITE_URL).strip()
    credit = (config.SOCIAL_VIDEO_MUSIC_CREDIT if music_credit is None else music_credit).strip()
    raw = export.model_dump() if isinstance(export, WeeklyMissionBoardExport) else dict(export)
    limit = int(raw.get("limit") or TOP_N)
    items = list(raw.get("items") or [])[:limit]
    date_label = _fmt_mb_date_label(raw)
    return _render_mb_with_cap(
        "social/mission_board_youtube_post.j2",
        items,
        YOUTUBE_MAX_CHARS,
        {
            "video_title": _clip_mb_youtube_title(date_label, len(items), limit),
            "date_label": date_label,
            "mission_board_url": str(raw.get("mission_board_url") or config.MISSION_BOARD_URL).strip(),
            "discord_url": invite_url,
            "music_credit": credit or None,
            "has_starter_issues": _has_starter_issues(items),
        },
    )


def build_mission_board_bluesky_post(
    export: WeeklyMissionBoardExport | dict,
    discord_url: str | None = None,
    music_credit: str | None = None,
) -> str:
    """Renders a `---`-delimited Bluesky thread where every post is <= 300 chars and URLs stay intact."""
    invite_url = (discord_url or config.DISCORD_INVITE_URL).strip()
    credit = (config.SOCIAL_VIDEO_MUSIC_CREDIT if music_credit is None else music_credit).strip()
    raw = export.model_dump() if isinstance(export, WeeklyMissionBoardExport) else dict(export)
    limit = int(raw.get("limit") or TOP_N)
    items = list(raw.get("items") or [])[:limit]
    date_label = _fmt_mb_date_label(raw)
    date_part = f" ({date_label})" if date_label else ""
    mb_url = str(raw.get("mission_board_url") or config.MISSION_BOARD_URL).strip()

    posts: list[str] = []
    if items:
        root = (
            f"⚡ Ecosystem Pulse: Active work across the Open Neuromorphic Collaboration Network{date_part}!\n\n"
            f"Project links & starter tags below 👇🧵\n\n"
            f"#OpenSource #NeuromorphicComputing #SpikingNeuralNetworks"
        )
        posts.append(_clip_text(root, BLUESKY_POST_MAX_CHARS))

        total = len(items)
        for idx, it in enumerate(items, start=1):
            rank = int(it.get("rank") or idx)
            project = clean(it.get("project_name")) or clean(it.get("repo")) or "Project"
            title = clean(it.get("title")) or "Open issue"
            url = str(it.get("url") or mb_url).strip()
            badge = str(it.get("priority_badge") or "Open Issue").strip()
            has_gfi = bool(it.get("has_good_first_issue"))
            has_hw = bool(it.get("has_help_wanted"))
            if has_gfi and has_hw:
                badge = "🌟 Good First Issue · 🤝 Help Wanted"
            elif has_gfi:
                badge = "🌟 Good First Issue"
            elif has_hw:
                badge = "🤝 Help Wanted"
            lang = clean(it.get("repo_language"))
            meta = f"{badge} · {lang}" if lang else badge
            header = f"{rank}/{total} [{project}] "
            footer = f"\n{meta}\n{url}"
            max_title = max(24, BLUESKY_POST_MAX_CHARS - len(header) - len(footer))
            clipped_title = _clip_text(title, max_title)
            reply = f"{header}{clipped_title}{footer}"
            if len(reply) > BLUESKY_POST_MAX_CHARS:
                # Fallback without meta line so URL is never truncated.
                footer_min = f"\n{url}"
                max_t_min = max(16, BLUESKY_POST_MAX_CHARS - len(header) - len(footer_min))
                reply = f"{header}{_clip_text(title, max_t_min)}{footer_min}"
            posts.append(reply)
    else:
        empty_root = (
            f"⚡ Open Neuromorphic Ecosystem Pulse{date_part}\n\n"
            f"Follow Collaboration Network projects: {mb_url}\n\n"
            f"#OpenSource #NeuromorphicComputing #SpikingNeuralNetworks"
        )
        posts.append(_clip_text(empty_root, BLUESKY_POST_MAX_CHARS))

    cta = (
        f"👉 Mission Board: {mb_url}\n"
        f"Discord: {invite_url}\n"
        f"Highlight your project by joining the ONM Collaboration Network!"
    )
    if len(cta) > BLUESKY_POST_MAX_CHARS:
        cta = f"👉 Mission Board: {mb_url}\nDiscord: {invite_url}"
    if credit:
        with_credit = f"{cta}\n\n{credit}"
        if len(with_credit) <= BLUESKY_POST_MAX_CHARS:
            cta = with_credit
    posts.append(cta)

    return BLUESKY_THREAD_SEP.join(posts)


def build_youtube_mission_board_comment(
    export: WeeklyMissionBoardExport | dict | None = None,
    discord_url: str | None = None,
) -> str:
    """Builds the owner's top-level YouTube Shorts comment for Mission Board editions."""
    invite_url = (discord_url or config.DISCORD_INVITE_URL).strip()
    raw = (
        export.model_dump()
        if isinstance(export, WeeklyMissionBoardExport)
        else (dict(export) if isinstance(export, dict) else {})
    )
    mb_url = str(raw.get("mission_board_url") or config.MISSION_BOARD_URL).strip()
    return (
        "⚡ Follow active development across the Open Neuromorphic Collaboration Network!\n\n"
        f"• Explore the Mission Board: {mb_url}\n"
        f"• Join the Open Neuromorphic Discord: {invite_url}\n"
        "• Looking for a starter task? Check issues tagged `good first issue` or `help wanted`!\n"
        "• Want to highlight your project? Join the ONM Collaboration Network: https://open-neuromorphic.org/supporters/\n\n"
        "Which open-source neuromorphic project are you following or building with? 👇"
    )


def build_youtube_comment_for_export(
    export: WeeklyTopPapersExport | WeeklyMissionBoardExport | dict | None = None,
    discord_url: str | None = None,
) -> str:
    if _is_mission_board_export(export):
        return build_youtube_mission_board_comment(export, discord_url=discord_url)
    return build_youtube_vote_comment(export, discord_url=discord_url)


def build_caption_for_platform(
    platform: str,
    export: WeeklyTopPapersExport | WeeklyMissionBoardExport | dict,
    discord_url: str | None = None,
    music_credit: str | None = None,
) -> str:
    if _is_mission_board_export(export):
        if platform == "linkedin":
            return build_mission_board_linkedin_post(export, discord_url=discord_url, music_credit=music_credit)
        if platform == "youtube":
            return build_mission_board_youtube_post(export, discord_url=discord_url, music_credit=music_credit)
        if platform == "bluesky":
            return build_mission_board_bluesky_post(export, discord_url=discord_url, music_credit=music_credit)
        raise ValueError(f"Unsupported social caption platform: {platform}")
    if platform == "linkedin":
        return build_linkedin_post(export, discord_url=discord_url, music_credit=music_credit)
    if platform == "youtube":
        return build_youtube_post(export, discord_url=discord_url, music_credit=music_credit)
    if platform == "bluesky":
        return build_bluesky_post(export, discord_url=discord_url, music_credit=music_credit)
    raise ValueError(f"Unsupported social caption platform: {platform}")
