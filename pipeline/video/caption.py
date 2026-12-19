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
) -> str:
    """Renders LinkedIn commentary for a WeeklyTopPapersExport via Jinja2."""
    invite_url = (discord_url or config.DISCORD_INVITE_URL).strip()
    raw = export.model_dump() if isinstance(export, WeeklyTopPapersExport) else dict(export)
    limit = int(raw.get("limit") or TOP_N)
    ranked = rank_items(list(raw.get("items") or []), limit=limit)

    feed_chan, disc_chan, disc_duration = channel_copy(raw)
    window_label = fmt_window(raw)

    template_items = []
    for it in ranked:
        template_items.append({
            "rank": it["rank"],
            "title": clean(it.get("title")) or "Untitled paper",
            "authors": fit_authors(it, max_chars=96, max_names=4) or "Unknown",
            "url": it.get("url") or f"https://arxiv.org/abs/{it.get('arxiv_id', '')}",
            "license_display": it.get("license_display") or "",
            "flame_count": int(it.get("flame_count") or 0),
            "thread_messages": int(it.get("thread_messages") or 0),
        })

    rendered = render_template(
        "social/linkedin_post.j2",
        items=template_items,
        limit=limit,
        window_label=window_label,
        feed_channel=feed_chan,
        discussion_channel=disc_chan,
        discussion_duration=disc_duration,
        discord_url=invite_url,
    ).strip()

    if len(rendered) > LINKEDIN_MAX_CHARS:
        rendered = rendered[: LINKEDIN_MAX_CHARS - 1].rstrip() + "…"
    return rendered
