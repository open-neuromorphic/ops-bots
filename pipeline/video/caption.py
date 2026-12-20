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
    window_label = fmt_window(raw)

    def _render_with_author_cap(max_chars: int, max_names: int) -> str:
        template_items = [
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
        return render_template(
            "social/linkedin_post.j2",
            items=template_items,
            limit=limit,
            window_label=window_label,
            feed_channel=feed_chan,
            discussion_channel=disc_chan,
            discussion_duration=disc_duration,
            discord_url=invite_url,
            music_credit=credit or None,
        ).strip()

    rendered = _render_with_author_cap(180, 10)
    if len(rendered) > LINKEDIN_MAX_CHARS:
        for max_chars, max_names in ((110, 5), (65, 3)):
            rendered = _render_with_author_cap(max_chars, max_names)
            if len(rendered) <= LINKEDIN_MAX_CHARS:
                break

    if len(rendered) > LINKEDIN_MAX_CHARS:
        rendered = rendered[: LINKEDIN_MAX_CHARS - 1].rstrip() + "…"
    return rendered
