from __future__ import annotations

import config
from models.onr import WeeklyTopPapersExport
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


def build_caption_for_platform(
    platform: str,
    export: WeeklyTopPapersExport,
    discord_url: str | None = None,
    music_credit: str | None = None,
) -> str:
    if platform == "linkedin":
        return build_linkedin_post(export, discord_url=discord_url, music_credit=music_credit)
    if platform == "youtube":
        return build_youtube_post(export, discord_url=discord_url, music_credit=music_credit)
    if platform == "bluesky":
        return build_bluesky_post(export, discord_url=discord_url, music_credit=music_credit)
    raise ValueError(f"Unsupported social caption platform: {platform}")
