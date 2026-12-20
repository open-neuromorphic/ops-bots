"""LinkedIn 4:5 (1080x1350) video slide templates (~35s)."""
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
    mix_hex,
    plural,
    rank_items,
    short_abstract,
)

NAME = "linkedin"
WIDTH = 1080
HEIGHT = 1350
SAFE_TOP = 36
SAFE_BOTTOM = 96
SAFE_X = 36
SAFE_HEIGHT = HEIGHT - SAFE_TOP - SAFE_BOTTOM

# Total stitched duration with XFADE_S = 0.50 across 7 slides:
# 4.5 + 5*5.8 + 4.5 - 6*0.50 = 35.0s
DUR = {"intro": 4.5, "entry": 5.8, "cta": 4.5}


def slide_duration_for(stem: str) -> float:
    if stem.startswith("00_"):
        return DUR["intro"]
    if stem.startswith("99_"):
        return DUR["cta"]
    return DUR["entry"]


def _author_color(t: dict) -> str:
    return mix_hex(t["secondary"], t["text_dark"], 0.42)


def slide_page(inner: str, t: dict, extra_css: str = "") -> str:
    logo = asset_uri("ONM-logo.png")
    wm_top = int(HEIGHT * 0.24)
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
{fonts_css()}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{width:{WIDTH}px;height:{HEIGHT}px;font-family:Inter,sans-serif;color:{t['text']};overflow:hidden;background:#f9fafb}}
.band{{position:absolute;left:0;right:0;height:14px;background:linear-gradient(120deg,{t['primary']},{t['secondary']} 60%,{t['accent']})}}
.band.top{{top:0}}
.band.bottom{{bottom:0}}
.watermark{{position:absolute;width:760px;right:-210px;top:{wm_top}px;opacity:.055;transform:rotate(-15deg)}}
.safe{{position:absolute;top:{SAFE_TOP}px;left:{SAFE_X}px;right:{SAFE_X}px;height:{SAFE_HEIGHT}px;display:flex;flex-direction:column}}
.ico{{width:36px;height:36px}}
{extra_css}
</style></head><body>
<svg width="0" height="0" style="position:absolute"><defs>
  <linearGradient id="gf" x1="0" y1="1" x2="0" y2="0">
    <stop offset="0" stop-color="#ea580c"/>
    <stop offset=".5" stop-color="#f97316"/>
    <stop offset="1" stop-color="#fbbf24"/>
  </linearGradient>
  <linearGradient id="gf-core" x1="0" y1="1" x2="0" y2="0">
    <stop offset="0" stop-color="#fde047"/>
    <stop offset="1" stop-color="#fef9c3"/>
  </linearGradient>
</defs></svg>
<div class="band top"></div><div class="band bottom"></div><img class="watermark" src="{logo}">
<div class="safe">{inner}</div></body></html>"""


def intro_slide(data: dict, items: list, t: dict) -> str:
    """Top-aligned infographic leaderboard & LinkedIn thumbnail with compact left-rail badges."""
    feed_chan, _, _ = channel_copy(data)
    logo = asset_uri("ONM-logo.png")
    author_col = _author_color(t)
    sub_col = mix_hex(t["text"], t["text_dark"], 0.45)
    muted_rank = mix_hex(t["primary"], t["text_dark"], 0.48)
    eyebrow_label = f"Open Neuromorphic · Weekly Top {len(items) if items else TOP_N}"

    rows = []
    for it in items:
        title = clean(it.get("title")) or "Untitled paper"
        size = 37 if len(title) <= 64 else (35 if len(title) <= 94 else 32)
        names = fit_authors(it, max_chars=122, max_names=5)
        flames = int(it.get("flame_count") or 0)
        vote_cls = "votes"
        if flames >= 100:
            vote_cls += " digits-3"
        if flames == 0:
            vote_cls += " zero"
        author_html = f'<div class="ra">{html.escape(names)}</div>' if names else ""
        rows.append(
            f'<div class="row r{it["rank"]}">'
            f'<div class="badge"><div class="n n{it["rank"]}">{it["rank"]}</div>'
            f'<div class="{vote_cls}">{FLAME}<span>{flames}</span></div></div>'
            f'<div class="rb"><div class="rt" style="font-size:{size}px">{html.escape(title)}</div>'
            f'{author_html}</div></div>'
        )

    if rows:
        wrap_cls = "spine-wrap single" if len(rows) == 1 else "spine-wrap"
        body = f'<div class="{wrap_cls}">{"".join(rows)}</div>'
    else:
        body = f'<div class="empty">No permissive open-access paper reached #{html.escape(feed_chan)} this week.<br>Be the first to vote!</div>'

    win_str = fmt_window(data)
    if win_str and feed_chan:
        sub_html = f"{html.escape(win_str)} · Voted {FLAME} in #{html.escape(feed_chan)}"
    elif feed_chan:
        sub_html = f"Voted {FLAME} in #{html.escape(feed_chan)}"
    else:
        sub_html = html.escape(win_str)

    css = f"""
.eyebrow{{display:flex;align-items:center;justify-content:center;gap:10px;font-size:21px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:{t['secondary']};margin-bottom:6px}}
.eyebrow img{{width:28px;height:28px}}
.h{{font-family:'Roboto Slab',serif;font-weight:700;font-size:50px;line-height:1.07;color:{t['text_dark']};margin:0 0 8px;text-align:center}}
.h em{{font-style:normal;background:linear-gradient(120deg,{t['primary']},{t['secondary']});-webkit-background-clip:text;color:transparent}}
.d{{font-size:25px;font-weight:600;color:{sub_col};margin-bottom:18px;text-align:center}}
.d .ico{{width:24px;height:24px;vertical-align:-4px;display:inline-block;margin:0 2px}}
.list{{flex:1;display:flex;flex-direction:column;justify-content:flex-start;min-height:0}}
.spine-wrap{{position:relative;display:flex;flex-direction:column;gap:13px;margin:0 -12px 0 -16px}}
.spine-wrap:not(.single)::before{{content:"";position:absolute;left:37px;top:52px;bottom:52px;width:4px;border-radius:2px;background:linear-gradient(180deg,{hex_rgba(t['primary'],0.48)},{hex_rgba(t['border'],0.95)});z-index:0}}
.row{{position:relative;z-index:1;display:flex;align-items:center;gap:16px;padding:10px 14px 10px 6px;border-radius:50px 20px 20px 50px;background:linear-gradient(90deg,{hex_rgba(t['text_light'],0.07)} 0%,rgba(255,255,255,.42) 56%,rgba(255,255,255,0) 100%)}}
.row.r1{{background:linear-gradient(90deg,{hex_rgba(t['primary'],0.16)} 0%,{hex_rgba(t['secondary'],0.06)} 52%,rgba(255,255,255,0) 100%)}}
.row.r2,.row.r3{{background:linear-gradient(90deg,{hex_rgba(t['primary'],0.09)} 0%,rgba(255,255,255,.48) 56%,rgba(255,255,255,0) 100%)}}
.badge{{flex:0 0 66px;width:66px;border-radius:33px 33px 18px 18px;background:#fff;box-shadow:0 5px 14px {hex_rgba(t['primary'],0.15)},0 0 0 2px {hex_rgba(t['border'],0.9)};display:flex;flex-direction:column;align-items:center;overflow:hidden}}
.row.r1 .badge{{box-shadow:0 6px 18px {hex_rgba(t['primary'],0.24)},0 0 0 2.5px {hex_rgba(t['primary'],0.45)}}}
.n{{width:66px;height:66px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-family:'Roboto Slab',serif;font-size:36px;font-weight:700;line-height:1;color:#fff;background:{muted_rank}}}
.n1{{background:linear-gradient(135deg,{t['primary']},{t['secondary']})}}
.n2,.n3{{background:{t['primary']}}}
.votes{{height:36px;width:100%;display:flex;align-items:center;justify-content:center;gap:3px;font-size:21px;font-weight:700;font-variant-numeric:tabular-nums;color:#9a3412;background:#fff7ed;border-top:1px solid #fed7aa}}
.votes.zero{{color:{t['text_light']};background:#f8fafc;border-top-color:{t['border']}}}
.votes.digits-3{{font-size:17px;gap:2px}}
.votes .ico{{width:19px;height:19px;flex:none}}
.votes.digits-3 .ico{{width:16px;height:16px}}
.rb{{flex:1;min-width:0}}
.rt{{font-family:'Roboto Slab',serif;font-weight:700;line-height:1.13;color:{t['text_dark']};display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}}
.ra{{font-size:27px;font-weight:600;line-height:1.22;color:{author_col};margin-top:6px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
.empty{{margin:auto;text-align:center;font-family:'Roboto Slab',serif;font-size:40px;line-height:1.35}}"""

    inner = (
        f'<div class="eyebrow"><img src="{logo}"><span>{html.escape(eyebrow_label)}</span></div>'
        f'<div class="h"><em>Hottest</em> neuromorphic<br>papers of the week</div>'
        f'<div class="d">{sub_html}</div>'
        f'<div class="list">{body}</div>'
    )
    return slide_page(inner, t, css)


def entry_slide(it: dict, total: int, data: dict, t: dict) -> str:
    """Top-aligned paper spotlight slide with pinned rank & license header across slides."""
    title = clean(it.get("title")) or "Untitled paper"
    tsize = 64 if len(title) <= 58 else (58 if len(title) <= 88 else 52)
    authors = fit_authors(it, max_chars=155, max_names=10)
    lic = it.get("license_display") or ""
    status = (it.get("status") or "").lower()
    arxiv_id = clean(it.get("arxiv_id") or "")
    _, disc_chan, _ = channel_copy(data)
    author_col = _author_color(t)
    muted_stat_col = mix_hex(t["text"], t["text_dark"], 0.65)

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

    abstract = short_abstract(it.get("abstract", ""), 260)
    authors_html = f'<div class="authors">{html.escape(authors)}</div>' if authors else ""
    abstract_html = f'<div class="abstract">{html.escape(abstract)}</div>' if abstract else ""

    foot_parts = ["Open Neuromorphic"]
    win_str = fmt_window(data)
    if win_str:
        foot_parts.append(win_str)
    if arxiv_id:
        foot_parts.append(f"arXiv:{arxiv_id}")
    foot_meta = " · ".join(foot_parts)

    css = f""".main{{flex:1;display:flex;flex-direction:column;justify-content:flex-start;padding:12px 12px 0}}
.head{{display:flex;align-items:center;justify-content:space-between;gap:16px;min-height:140px;padding-bottom:18px;border-bottom:2px solid {hex_rgba(t['border'],0.95)}}}
.rank{{font-family:'Roboto Slab',serif;font-weight:700;font-size:136px;line-height:1;background:linear-gradient(135deg,{t['primary']},{t['secondary']});-webkit-background-clip:text;color:transparent}}
.rank small{{font-size:44px;margin-left:6px}}
.chips{{display:flex;gap:10px;flex-wrap:wrap;justify-content:flex-end}}
.chip{{display:inline-flex;align-items:center;gap:7px;font-size:28px;font-weight:700;color:{author_col};border:2.5px solid {t['secondary']};border-radius:999px;padding:6px 18px;background:#fff}}
.chip .ico{{width:24px;height:24px;flex:none}}
.chip-live{{color:{t['primary']};border-color:{t['primary']}}}
.title{{font-family:'Roboto Slab',serif;font-weight:700;font-size:{tsize}px;line-height:1.14;color:{t['text_dark']};margin:26px 0 18px;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}}
.authors{{font-size:40px;line-height:1.24;color:{author_col};font-weight:600;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}}
.abstract{{font-size:34px;line-height:1.38;color:{t['text_dark']};margin-top:26px;padding-left:22px;border-left:6px solid {t['accent']};display:-webkit-box;-webkit-line-clamp:5;-webkit-box-orient:vertical;overflow:hidden}}
.stats{{display:flex;gap:30px;margin-top:28px;font-size:40px;font-weight:700;color:{t['text_dark']};flex-wrap:wrap}}
.stat{{display:flex;align-items:center;gap:10px}}.stat .ico{{width:36px;height:36px}}.stat.muted{{color:{muted_stat_col};font-weight:600}}
.dots{{display:flex;gap:14px;justify-content:center;margin-top:14px}}
.dots i{{width:14px;height:14px;border-radius:50%;background:{t['border']}}}.dots i.on{{background:{t['primary']};width:40px;border-radius:7px}}
.foot-meta{{margin-top:10px;text-align:center;font-size:23px;font-weight:500;color:{muted_stat_col}}}"""

    return slide_page(
        f"""<div class="main">
<div class="head"><div class="rank">#{it['rank']}<small>/ {total}</small></div><div class="chips">{''.join(chips)}</div></div>
<div class="title">{html.escape(title)}</div>
{authors_html}
{abstract_html}
<div class="stats"><span class="{vote_stat_cls}">{FLAME}{plural(flames, 'vote')}</span>{comment_stat}{part_stat}</div>
</div><div class="dots">{dots}</div><div class="foot-meta">{html.escape(foot_meta)}</div>""",
        t,
        css,
    )


def cta_slide(data: dict, t: dict, discord_url: str) -> str:
    """Top-aligned, full-canvas LinkedIn Discord callout."""
    feed_chan, disc_chan, window_label = channel_copy(data)
    short = discord_url.replace("https://", "")
    logo = asset_uri("ONM-logo.png")
    author_col = _author_color(t)
    desc_col = mix_hex(t["text"], t["text_dark"], 0.45)

    step1_title = f"Vote in #{feed_chan}"
    step1_desc = f"Daily papers drop automatically. React {FLAME} to rank next week’s Top {TOP_N}."
    if disc_chan != feed_chan:
        step2_title = f"Discuss in #{disc_chan}"
        step2_desc = f"React {BUBBLE} on any paper to open a {window_label} discussion thread."
    else:
        step2_title = "Start a paper thread"
        step2_desc = f"React {BUBBLE} on any paper to open a {window_label} community discussion."

    css = f""".main{{flex:1;display:flex;flex-direction:column;justify-content:flex-start;align-items:center;text-align:center;padding:18px 4px 0}}
.olog{{width:148px;height:148px}}
.oname{{font-size:46px;font-weight:700;color:{t['text_dark']};margin:10px 0 26px}}
.big{{font-family:'Roboto Slab',serif;font-weight:700;font-size:76px;line-height:1.07;color:{t['text_dark']};max-width:980px;margin-bottom:36px}}
.big em{{font-style:normal;background:linear-gradient(120deg,{t['primary']},{t['secondary']});-webkit-background-clip:text;color:transparent}}
.steps{{width:100%;max-width:990px;display:flex;flex-direction:column;gap:24px;margin-bottom:40px;text-align:left}}
.step{{display:flex;align-items:center;gap:24px;padding:24px 28px 24px 20px;border-radius:999px 28px 28px 999px;background:linear-gradient(90deg,{hex_rgba(t['primary'],0.14)} 0%,{hex_rgba(t['secondary'],0.055)} 68%,rgba(255,255,255,0) 100%)}}
.s-ico{{flex:0 0 100px;width:100px;height:100px;border-radius:50%;background:#fff;box-shadow:0 8px 22px {hex_rgba(t['primary'],0.16)},0 0 0 2px {hex_rgba(t['border'],0.9)};display:flex;align-items:center;justify-content:center;color:{t['primary']}}}
.s-ico .ico{{width:50px;height:50px}}
.s-title{{font-family:'Roboto Slab',serif;font-weight:700;font-size:40px;line-height:1.15;color:{t['text_dark']}}}
.s-desc{{font-size:31px;line-height:1.32;color:{desc_col};margin-top:6px}}
.s-desc .ico{{width:30px;height:30px;vertical-align:-5px;display:inline-block;margin:0 2px}}
.link{{width:100%;max-width:900px;font-size:46px;font-weight:700;color:#fff;padding:26px 44px;border-radius:999px;background:linear-gradient(120deg,{t['primary']},{t['secondary']});box-shadow:0 14px 34px {hex_rgba(t['primary'],0.30)}}}
.foot{{margin-top:24px;font-size:33px;font-weight:600;color:{author_col}}}"""

    inner = f"""<div class="main">
<img class="olog" src="{logo}"><div class="oname">Open Neuromorphic</div>
<div class="big">Spotlight the best<br><em>neuromorphic</em> research</div>
<div class="steps">
  <div class="step"><div class="s-ico">{FLAME}</div><div><div class="s-title">{html.escape(step1_title)}</div><div class="s-desc">{step1_desc}</div></div></div>
  <div class="step"><div class="s-ico">{BUBBLE}</div><div><div class="s-title">{html.escape(step2_title)}</div><div class="s-desc">{step2_desc}</div></div></div>
</div>
<div class="link">Join on Discord · Link in post</div>
<div class="foot">{html.escape(short)} · open-neuromorphic.org</div></div>"""
    return slide_page(inner, t, css)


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
