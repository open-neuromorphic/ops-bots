"""YouTube Shorts 9:16 (1080x1920) dark-mode Neuromorphic Landscape slide templates (~50s)."""
from __future__ import annotations

import html

from pipeline.video.slides_common import (
    BUBBLE,
    FLAME,
    PEOPLE,
    TOP_N,
    asset_uri,
    channel_copy,
    clean,
    fit_authors,
    fmt_window,
    fonts_css,
    hex_rgba,
    plural,
    rank_items,
    short_abstract,
)

NAME = "youtube"
WIDTH = 1080
HEIGHT = 1920

# Safe margins for YouTube Shorts player chrome:
# top clears header/search; bottom clears handle/title/audio bar; lower-right padding clears Like/Share rail.
SAFE_TOP = 128
SAFE_BOTTOM = 260
SAFE_LEFT = 48
SAFE_RIGHT = 48
RIGHT_RAIL_PAD = 88
CTA_SIDE_MARGIN = 96
SAFE_HEIGHT = HEIGHT - SAFE_TOP - SAFE_BOTTOM

# Total stitched duration with XFADE_S = 0.50 across 7 slides:
# 6.5 + 5*8.0 + 6.5 - 6*0.50 = 50.0s
DUR = {"intro": 6.5, "entry": 8.0, "cta": 6.5}

BG_BASE = "#0e1621"
INK = "#f4f7fb"
AUTHOR_INK = "#dce7f3"
BODY_SLATE = "#cad7e6"
MUTED_META = "#8fa2b8"

TEAL = "#64b5b6"
CORAL = "#df7847"
GOLD = "#e0b758"
PLUM = "#b07eb2"
COBALT = "#6396c4"
SAGE = "#84a878"

_RANK_ACCENTS = {
    1: TEAL,
    2: GOLD,
    3: CORAL,
    4: COBALT,
    5: PLUM,
}

_BG_GEOMETRY_SVG = (
    '<svg class="bg-net" viewBox="0 0 1080 1920" preserveAspectRatio="none" aria-hidden="true">'
    '<g fill="none" stroke-width="1.4">'
    '<polygon points="88,1500 138,1471 188,1500 188,1558 138,1587 88,1558" stroke="rgba(100,181,182,0.08)"/>'
    '<polygon points="188,1500 238,1471 288,1500 288,1558 238,1587 188,1558" stroke="rgba(99,150,196,0.06)"/>'
    '<polygon points="138,1413 188,1384 238,1413 238,1471 188,1500 138,1413" stroke="rgba(100,181,182,0.06)"/>'
    '<polygon points="885,126 935,97 985,126 985,184 935,213 885,184" stroke="rgba(100,181,182,0.08)"/>'
    '<polygon points="935,213 985,184 1035,213 1035,271 985,300 935,271" stroke="rgba(224,183,88,0.06)"/>'
    '<line x1="935" y1="184" x2="1040" y2="320" stroke="rgba(100,181,182,0.07)"/>'
    '<line x1="138" y1="1471" x2="40" y2="1330" stroke="rgba(99,150,196,0.07)"/>'
    '</g>'
    '<g opacity="0.11">'
    '<circle cx="998" cy="152" r="24" fill="#df7847"/>'
    '<polygon points="914,226 942,210 970,226 970,258 942,274 914,258" fill="#64b5b6"/>'
    '<polygon points="1012,272 1044,326 980,326" fill="#e0b758"/>'
    '<rect x="74" y="1464" width="32" height="32" rx="4" fill="#b07eb2"/>'
    '<circle cx="154" cy="1538" r="18" fill="#84a878"/>'
    '<circle cx="82" cy="1550" r="10" fill="#64b5b6"/>'
    '</g>'
    '</svg>'
)


def slide_duration_for(stem: str) -> float:
    if stem.startswith("00_"):
        return DUR["intro"]
    if stem.startswith("99_"):
        return DUR["cta"]
    return DUR["entry"]


def _format_intro_authors_html(it: dict) -> str:
    text = fit_authors(it, max_chars=115, max_names=6)
    if not text:
        return ""
    if " + " in text and text.endswith(" more"):
        lead, tail = text.rsplit(" + ", 1)
        return f'{html.escape(lead)}<span class="more"> · +{html.escape(tail)}</span>'
    return html.escape(text)


def _entry_cta_variant(rank: int, total: int, feed_chan: str, disc_chan: str) -> tuple[str, str, str, str]:
    """Returns (icon_svg, icon_tone_class, headline, subline) split cleanly across slides."""
    variants = [
        (
            FLAME,
            "warm",
            "Support open-source neuromorphic research",
            "Like & Subscribe to back open-access science",
        ),
        (
            BUBBLE,
            "teal",
            "Join our Discord community",
            f"Vote {FLAME} in #{feed_chan} · link in description",
        ),
        (
            PEOPLE,
            "cobalt",
            "Grow open-science & open-hardware reach",
            "Hit Like & Subscribe to back community-led SNNs",
        ),
        (
            BUBBLE,
            "teal",
            "Help pick next week’s Top 5",
            f"Join Discord · vote or discuss in #{disc_chan}",
        ),
        (
            FLAME,
            "warm",
            "Like, Subscribe & join us on Discord",
            "Every reaction supports open-science neuromorphics",
        ),
    ]
    if total <= 1:
        return variants[4]
    return variants[(max(1, rank) - 1) % len(variants)]


def slide_page(inner: str, t: dict, extra_css: str = "", safe_class: str = "") -> str:
    logo = asset_uri("ONM-logo.png")
    wm_top = int(HEIGHT * 0.27)
    safe_cls = f"safe {safe_class}".strip()
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
{fonts_css()}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{width:{WIDTH}px;height:{HEIGHT}px;font-family:Inter,sans-serif;color:{BODY_SLATE};overflow:hidden;background:{BG_BASE};background-image:radial-gradient(ellipse 75% 52% at 50% 24%,rgba(44,78,98,.44),transparent 72%),radial-gradient(ellipse 68% 48% at 18% 82%,rgba(28,48,70,.36),transparent 70%),radial-gradient(ellipse 95% 95% at 50% 50%,transparent 55%,rgba(5,9,15,.55) 100%)}}
.bg-net{{position:absolute;inset:0;width:{WIDTH}px;height:{HEIGHT}px;pointer-events:none;z-index:0}}
.band{{position:absolute;left:0;right:0;height:8px;background:linear-gradient(90deg,{TEAL} 0%,{COBALT} 28%,{PLUM} 54%,{CORAL} 78%,{GOLD} 100%);opacity:.9;z-index:3}}
.band.top{{top:0}}
.band.bottom{{bottom:0}}
.watermark{{position:absolute;width:720px;right:-210px;top:{wm_top}px;opacity:.038;transform:rotate(-15deg);filter:brightness(1.4);z-index:1}}
.safe{{position:absolute;top:{SAFE_TOP}px;left:{SAFE_LEFT}px;right:{SAFE_RIGHT}px;height:{SAFE_HEIGHT}px;display:flex;flex-direction:column;z-index:2}}
.ico{{width:36px;height:36px}}
{extra_css}
</style></head><body>
<svg width="0" height="0" style="position:absolute"><defs>
  <linearGradient id="gf" x1="0" y1="1" x2="0" y2="0">
    <stop offset="0" stop-color="#df7847"/>
    <stop offset=".55" stop-color="#f59e0b"/>
    <stop offset="1" stop-color="#fde047"/>
  </linearGradient>
  <linearGradient id="gf-core" x1="0" y1="1" x2="0" y2="0">
    <stop offset="0" stop-color="#fef08a"/>
    <stop offset="1" stop-color="#ffffff"/>
  </linearGradient>
</defs></svg>
{_BG_GEOMETRY_SVG}
<div class="band top"></div><div class="band bottom"></div><img class="watermark" src="{logo}">
<div class="{safe_cls}">{inner}</div></body></html>"""


def intro_slide(data: dict, items: list, t: dict) -> str:
    """9:16 Top-5 overview with spacious thumbnail-readable masthead and large mobile typography."""
    feed_chan, _, _ = channel_copy(data)
    logo = asset_uri("ONM-logo.png")
    eyebrow_label = f"Open Neuromorphic · Weekly Top {len(items) if items else TOP_N}"
    win_str = fmt_window(data)

    rows = []
    for it in items:
        rank = int(it["rank"])
        accent = _RANK_ACCENTS.get(rank, TEAL)
        title = clean(it.get("title")) or "Untitled paper"
        size = 42 if len(title) <= 52 else (39 if len(title) <= 82 else 36)
        authors_inner = _format_intro_authors_html(it)
        flames = int(it.get("flame_count") or 0)
        vote_cls = "votes"
        if flames >= 100:
            vote_cls += " digits-3"
        if flames == 0:
            vote_cls += " zero"
        author_html = f'<div class="ra">{authors_inner}</div>' if authors_inner else ""
        rank_str = f"{rank:02d}"
        rows.append(
            f'<div class="row r{rank}" style="--accent:{accent}">'
            f'<div class="idx"><div class="num">{rank_str}</div>'
            f'<div class="{vote_cls}">{FLAME}<span>{flames}</span></div></div>'
            f'<div class="rb"><div class="rt" style="font-size:{size}px">{html.escape(title)}</div>'
            f'{author_html}</div></div>'
        )

    if rows:
        list_cls = "list" if len(rows) >= 4 else "list compact"
        body = f'<div class="{list_cls}">{"".join(rows)}</div>'
    else:
        body = (
            f'<div class="list empty-wrap"><div class="empty">'
            f'No permissive open-access paper reached #{html.escape(feed_chan)} this week.<br>'
            f'Be the first to vote!</div></div>'
        )

    meta_parts = []
    if win_str:
        meta_parts.append(html.escape(win_str))
    if feed_chan:
        meta_parts.append(f"{FLAME} in #{html.escape(feed_chan)}")
    meta_html = f'<div class="dateline">{" · ".join(meta_parts)}</div>' if meta_parts else ""

    css = f"""
.mast{{flex:none;padding:22px 0 42px}}
.topbar{{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:22px}}
.eyebrow{{display:flex;align-items:center;gap:10px;font-size:23px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:{TEAL}}}
.eyebrow img{{width:32px;height:32px;filter:brightness(1.18) drop-shadow(0 2px 10px rgba(100,181,182,.32))}}
.dateline{{display:flex;align-items:center;gap:6px;font-size:23px;font-weight:600;letter-spacing:.02em;color:{MUTED_META};white-space:nowrap}}
.dateline .ico{{width:23px;height:23px;flex:none}}
.h{{font-family:'Roboto Slab',serif;font-weight:700;font-size:82px;line-height:1.06;letter-spacing:-.022em;color:{INK}}}
.h em{{font-style:normal;background:linear-gradient(120deg,{TEAL} 0%,{GOLD} 100%);-webkit-background-clip:text;color:transparent}}
.list{{flex:1;display:flex;flex-direction:column;gap:16px;min-height:0}}
.list.compact{{justify-content:flex-start;gap:24px;padding-top:12px}}
.list.empty-wrap{{justify-content:center}}
.row{{position:relative;flex:1;display:flex;align-items:center;gap:18px;padding:12px {RIGHT_RAIL_PAD}px 12px 20px;border-radius:18px;background:linear-gradient(90deg,rgba(255,255,255,.042) 0%,rgba(255,255,255,.014) 100%)}}
.list.compact .row{{flex:0 0 auto;padding:24px {RIGHT_RAIL_PAD}px 24px 22px}}
.row.r1{{background:linear-gradient(90deg,{hex_rgba(TEAL,0.145)} 0%,{hex_rgba(COBALT,0.065)} 62%,rgba(255,255,255,.018) 100%)}}
.row::before{{content:"";position:absolute;left:0;top:16px;bottom:16px;width:4px;border-radius:2px;background:var(--accent)}}
.idx{{flex:0 0 76px;width:76px;display:flex;flex-direction:column;align-items:center;justify-content:center}}
.num{{font-family:'Roboto Slab',serif;font-weight:700;font-size:54px;line-height:.94;letter-spacing:-.03em;font-variant-numeric:tabular-nums;color:var(--accent)}}
.votes{{margin-top:9px;height:38px;min-width:70px;padding:0 11px;border-radius:999px;display:inline-flex;align-items:center;justify-content:center;gap:5px;font-size:23px;font-weight:700;font-variant-numeric:tabular-nums;color:#ffd0a6;background:rgba(223,120,71,.20)}}
.votes.zero{{color:{MUTED_META};background:rgba(255,255,255,.06)}}
.votes.digits-3{{font-size:19px;padding:0 6px;gap:2px}}
.votes .ico{{width:19px;height:19px;flex:none}}
.votes.digits-3 .ico{{width:16px;height:16px}}
.rb{{flex:1;min-width:0}}
.rt{{font-family:Inter,sans-serif;font-weight:700;line-height:1.14;letter-spacing:-.018em;color:{INK};display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}}
.ra{{font-family:Inter,sans-serif;font-size:33px;font-weight:500;line-height:1.22;letter-spacing:-.004em;color:{AUTHOR_INK};margin-top:8px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
.ra .more{{font-size:28px;font-weight:500;color:{MUTED_META}}}
.empty{{text-align:center;font-family:'Roboto Slab',serif;font-size:42px;line-height:1.35;color:{INK}}}"""

    inner = (
        f'<div class="mast">'
        f'<div class="topbar"><div class="eyebrow"><img src="{logo}"><span>{html.escape(eyebrow_label)}</span></div>{meta_html}</div>'
        f'<div class="h"><em>Hottest</em> neuromorphic<br>papers of the week</div>'
        f'</div>'
        f'{body}'
    )
    return slide_page(inner, t, css, safe_class="safe-intro")


def entry_slide(it: dict, total: int, data: dict, t: dict) -> str:
    """9:16 editorial paper spotlight with large mobile typography and unified footer+pager."""
    title = clean(it.get("title")) or "Untitled paper"
    tsize = 72 if len(title) <= 52 else (64 if len(title) <= 84 else 56)
    authors = fit_authors(it, max_chars=180, max_names=10)
    lic = it.get("license_display") or ""
    status = (it.get("status") or "").lower()
    arxiv_id = clean(it.get("arxiv_id") or "")
    feed_chan, disc_chan, _ = channel_copy(data)

    chips = []
    if lic:
        chips.append(f'<span class="chip">{html.escape(lic)}</span>')
    if status == "active":
        chips.append(f'<span class="chip chip-live">{BUBBLE}Active Thread</span>')

    flames = int(it.get("flame_count") or 0)
    comments = int(it.get("thread_messages") or 0)
    participants = int(it.get("participant_count") or 0)

    vote_stat_cls = "stat" if flames > 0 else "stat muted"
    if comments > 0:
        comment_stat = f'<span class="stat muted">{BUBBLE}{plural(comments, "comment")}</span>'
        part_stat = f'<span class="stat muted">{PEOPLE}{participants}</span>' if participants > 0 else ""
    else:
        prompt = f"Discuss in #{disc_chan}" if status == "active" and len(disc_chan) <= 16 else "Discuss on Discord"
        comment_stat = f'<span class="stat muted">{BUBBLE}{html.escape(prompt)}</span>'
        part_stat = ""

    dots = "".join(f'<i class="{"on" if i == it["rank"] else ""}"></i>' for i in range(1, total + 1))

    abstract = short_abstract(it.get("abstract", ""), 400)
    authors_html = f'<div class="authors">{html.escape(authors)}</div>' if authors else ""
    abstract_html = f'<div class="abstract-card"><div class="abstract">{html.escape(abstract)}</div></div>' if abstract else ""

    cta_icon, cta_tone, cta_head, cta_sub = _entry_cta_variant(
        int(it["rank"]), total, html.escape(feed_chan), html.escape(disc_chan)
    )

    foot_parts = ["Open Neuromorphic"]
    win_str = fmt_window(data)
    if win_str:
        foot_parts.append(win_str)
    if arxiv_id:
        foot_parts.append(f"arXiv:{arxiv_id}")
    foot_meta = " · ".join(foot_parts)

    css = f""".main{{flex:1;display:flex;flex-direction:column;justify-content:flex-start;padding:18px 0 0}}
.head{{display:flex;align-items:center;justify-content:space-between;gap:14px;min-height:136px;flex-wrap:wrap}}
.rank{{font-family:'Roboto Slab',serif;font-weight:700;font-size:154px;line-height:1;letter-spacing:-.02em;background:linear-gradient(135deg,{TEAL} 0%,{COBALT} 60%,{GOLD} 100%);-webkit-background-clip:text;color:transparent}}
.rank small{{font-size:48px;font-weight:500;margin-left:6px;color:{MUTED_META};-webkit-text-fill-color:{MUTED_META}}}
.chips{{display:flex;gap:10px;flex-wrap:wrap;justify-content:flex-end}}
.chip{{display:inline-flex;align-items:center;gap:8px;font-size:30px;font-weight:600;letter-spacing:.04em;color:#a5e3e3;border:1.5px solid rgba(100,181,182,.42);border-radius:999px;padding:9px 24px;background:rgba(100,181,182,.11)}}
.chip .ico{{width:26px;height:26px;flex:none}}
.chip-live{{color:#fbd38d;border-color:rgba(224,183,88,.45);background:rgba(224,183,88,.11)}}
.title{{font-family:'Roboto Slab',serif;font-weight:700;font-size:{tsize}px;line-height:1.14;letter-spacing:-.015em;color:{INK};margin:18px 0 16px;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}}
.authors{{font-size:43px;line-height:1.24;letter-spacing:-.004em;color:{AUTHOR_INK};font-weight:600;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}}
.lower{{margin-top:24px;padding-right:{RIGHT_RAIL_PAD}px}}
.abstract-card{{position:relative;padding:24px 28px 24px 32px;border-radius:18px;background:rgba(255,255,255,.030);border:1px solid rgba(148,179,206,.11)}}
.abstract-card::before{{content:"";position:absolute;left:0;top:18px;bottom:18px;width:4px;border-radius:2px;background:linear-gradient(180deg,{TEAL} 0%,{CORAL} 55%,{GOLD} 100%)}}
.abstract{{font-size:43px;font-weight:400;line-height:1.38;color:{BODY_SLATE};display:-webkit-box;-webkit-line-clamp:7;-webkit-box-orient:vertical;overflow:hidden}}
.stats{{display:flex;gap:14px;margin-top:22px;font-size:38px;font-weight:700;font-variant-numeric:tabular-nums;color:{INK};flex-wrap:wrap}}
.stat{{display:inline-flex;align-items:center;gap:10px;padding:13px 26px;border-radius:999px;background:rgba(255,255,255,.045);border:1px solid rgba(148,179,206,.14)}}
.stat .ico{{width:34px;height:34px;flex:none}}.stat.muted{{color:{AUTHOR_INK};font-weight:600}}
.foot-block{{margin-top:auto;padding-top:18px;padding-right:{RIGHT_RAIL_PAD}px}}
.slide-cta{{display:flex;align-items:center;gap:20px;padding:20px 26px;margin-bottom:20px;border-radius:18px;background:linear-gradient(90deg,rgba(100,181,182,.09) 0%,rgba(99,150,196,.045) 60%,rgba(255,255,255,.020) 100%);border:1px solid rgba(148,179,206,.16)}}
.c-ico{{flex:0 0 64px;width:64px;height:64px;border-radius:50%;display:flex;align-items:center;justify-content:center}}
.c-ico.warm{{background:rgba(223,120,71,.18);border:1.5px solid rgba(223,120,71,.36)}}
.c-ico.teal{{background:rgba(100,181,182,.16);border:1.5px solid rgba(100,181,182,.36);color:{TEAL}}}
.c-ico.cobalt{{background:rgba(99,150,196,.18);border:1.5px solid rgba(99,150,196,.38);color:{COBALT}}}
.c-ico .ico{{width:34px;height:34px}}
.c-txt{{flex:1;min-width:0}}
.c-head{{font-family:Inter,sans-serif;font-weight:700;font-size:36px;line-height:1.18;letter-spacing:-.012em;color:{INK}}}
.c-sub{{font-size:32px;font-weight:500;line-height:1.28;color:{AUTHOR_INK};margin-top:6px}}
.c-sub .ico{{width:28px;height:28px;vertical-align:-5px;display:inline-block;margin:0 2px}}
.foot-row{{display:flex;align-items:center;justify-content:space-between;gap:16px}}
.foot-meta{{font-size:27px;font-weight:500;color:{MUTED_META};white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.dots{{display:flex;gap:10px;align-items:center;flex:none}}
.dots i{{width:13px;height:13px;border-radius:50%;background:rgba(255,255,255,.18)}}.dots i.on{{background:{TEAL};width:38px;border-radius:7px}}"""

    return slide_page(
        f"""<div class="main">
<div class="head"><div class="rank">#{it['rank']}<small>/ {total}</small></div><div class="chips">{''.join(chips)}</div></div>
<div class="title">{html.escape(title)}</div>
{authors_html}
<div class="lower">{abstract_html}
<div class="stats"><span class="{vote_stat_cls}">{FLAME}{plural(flames, 'vote')}</span>{comment_stat}{part_stat}</div>
</div></div>
<div class="foot-block">
<div class="slide-cta"><div class="c-ico {cta_tone}">{cta_icon}</div><div class="c-txt"><div class="c-head">{html.escape(cta_head)}</div><div class="c-sub">{cta_sub}</div></div></div>
<div class="foot-row"><div class="foot-meta">{html.escape(foot_meta)}</div><div class="dots">{dots}</div></div>
</div>""",
        t,
        css,
    )


def cta_slide(data: dict, t: dict, discord_url: str) -> str:
    """Symmetrically centered 9:16 Discord + Like/Subscribe CTA inside YouTube Shorts safe zone."""
    feed_chan, disc_chan, window_label = channel_copy(data)
    short = discord_url.replace("https://", "")
    logo = asset_uri("ONM-logo.png")

    step1_title = f"Vote in #{feed_chan}"
    step1_desc = f"Daily papers drop automatically. React {FLAME} to rank next week’s Top {TOP_N}."
    if disc_chan != feed_chan:
        step2_title = f"Discuss in #{disc_chan}"
        step2_desc = f"React {BUBBLE} on any paper to open a {window_label} discussion thread."
    else:
        step2_title = "Start a paper thread"
        step2_desc = f"React {BUBBLE} on any paper to open a {window_label} community discussion."

    css = f"""
.safe.safe-cta{{left:{CTA_SIDE_MARGIN}px;right:{CTA_SIDE_MARGIN}px}}
.main{{flex:1;display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center;padding:0}}
.olog{{width:168px;height:168px;filter:brightness(1.16) drop-shadow(0 8px 26px rgba(100,181,182,.30))}}
.oname{{font-size:54px;font-weight:700;letter-spacing:-.015em;color:{INK};margin:14px 0 32px}}
.big{{font-family:'Roboto Slab',serif;font-weight:700;font-size:80px;line-height:1.08;letter-spacing:-.02em;color:{INK};max-width:880px;margin-bottom:44px}}
.big em{{font-style:normal;background:linear-gradient(120deg,{TEAL} 0%,{GOLD} 100%);-webkit-background-clip:text;color:transparent}}
.steps{{width:100%;display:flex;flex-direction:column;gap:26px;margin-bottom:46px;text-align:left}}
.step{{display:flex;align-items:center;gap:24px;padding:30px 34px;border-radius:24px;background:rgba(255,255,255,.045);border:1.5px solid rgba(148,179,206,.16);box-shadow:0 14px 32px rgba(0,0,0,.22)}}
.s-ico{{flex:0 0 92px;width:92px;height:92px;border-radius:50%;display:flex;align-items:center;justify-content:center}}
.s-ico.flame{{background:rgba(223,120,71,.18);border:1.5px solid rgba(223,120,71,.36)}}
.s-ico.chat{{background:rgba(100,181,182,.16);border:1.5px solid rgba(100,181,182,.36);color:{TEAL}}}
.s-ico .ico{{width:46px;height:46px}}
.s-title{{font-family:Inter,sans-serif;font-weight:700;font-size:42px;line-height:1.18;letter-spacing:-.015em;color:{INK}}}
.s-desc{{font-size:35px;font-weight:500;line-height:1.34;color:{AUTHOR_INK};margin-top:8px}}
.s-desc .ico{{width:32px;height:32px;vertical-align:-5px;display:inline-block;margin:0 2px}}
.link{{width:100%;font-size:44px;font-weight:700;letter-spacing:-.01em;color:#ffffff;padding:26px 36px;border-radius:999px;background:linear-gradient(120deg,#3d9194 0%,#4f79ab 55%,#7c5c94 100%);box-shadow:0 16px 38px rgba(61,145,148,.30)}}
.foot{{margin-top:28px;font-size:34px;font-weight:600;letter-spacing:-.005em;color:{TEAL}}}
.subfoot{{margin-top:12px;font-size:30px;font-weight:500;color:{AUTHOR_INK}}}"""

    inner = f"""<div class="main">
<img class="olog" src="{logo}"><div class="oname">Open Neuromorphic</div>
<div class="big">Spotlight the best<br><em>neuromorphic</em> research</div>
<div class="steps">
  <div class="step"><div class="s-ico flame">{FLAME}</div><div><div class="s-title">{html.escape(step1_title)}</div><div class="s-desc">{step1_desc}</div></div></div>
  <div class="step"><div class="s-ico chat">{BUBBLE}</div><div><div class="s-title">{html.escape(step2_title)}</div><div class="s-desc">{step2_desc}</div></div></div>
</div>
<div class="link">Join on Discord · Link in description</div>
<div class="foot">{html.escape(short)} · open-neuromorphic.org</div>
<div class="subfoot">Like &amp; Subscribe to support open-science neuromorphics</div></div>"""
    return slide_page(inner, t, css, safe_class="safe-cta")


def build_slides(
    data: dict,
    theme: dict,
    discord_url: str,
    force_rerank: bool = False,
    include_cta: bool = True,
) -> list[tuple[str, str, float]]:
    items = rank_items(list(data.get("items") or []), limit=data.get("limit") or TOP_N, force_rerank=force_rerank)
    specs: list[tuple[str, str, float]] = [
        ("00_intro", intro_slide(data, items, theme), DUR["intro"]),
        *[(f"{it['rank']:02d}_paper", entry_slide(it, len(items), data, theme), DUR["entry"]) for it in items],
    ]
    if include_cta:
        specs.append(("99_cta", cta_slide(data, theme, discord_url=discord_url), DUR["cta"]))
    return specs
