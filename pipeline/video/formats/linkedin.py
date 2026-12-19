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
SAFE_TOP = 54
SAFE_BOTTOM = 54
SAFE_X = 56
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
    """Infographic leaderboard opening frame & custom LinkedIn video thumbnail."""
    feed_chan, _, _ = channel_copy(data)
    logo = asset_uri("ONM-logo.png")
    muted_rank = mix_hex(t["primary"], t["text_light"], 0.28)
    eyebrow_label = f"Open Neuromorphic · Weekly Top {len(items) if items else TOP_N}"

    rows = []
    for it in items:
        title = clean(it.get("title")) or "Untitled paper"
        size = 31 if len(title) <= 76 else 29
        names = fit_authors(it, max_chars=104, max_names=5)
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
        body = f'<div class="empty">No paper reached #{html.escape(feed_chan)} this week.<br>Be the first to vote!</div>'

    win_str = fmt_window(data)
    if win_str and feed_chan:
        sub_html = f"{html.escape(win_str)} · Voted {FLAME} in #{html.escape(feed_chan)}"
    elif feed_chan:
        sub_html = f"Voted {FLAME} in #{html.escape(feed_chan)}"
    else:
        sub_html = html.escape(win_str)

    css = f"""
.eyebrow{{display:flex;align-items:center;justify-content:center;gap:10px;font-size:21px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:{t['secondary']};margin-bottom:8px}}
.eyebrow img{{width:28px;height:28px}}
.h{{font-family:'Roboto Slab',serif;font-weight:700;font-size:52px;line-height:1.08;color:{t['text_dark']};margin:0 0 8px;text-align:center}}
.h em{{font-style:normal;background:linear-gradient(120deg,{t['primary']},{t['secondary']});-webkit-background-clip:text;color:transparent}}
.d{{font-size:25px;font-weight:500;color:{t['text']};margin-bottom:20px;text-align:center}}
.d .ico{{width:25px;height:25px;vertical-align:-4px;display:inline-block;margin:0 2px}}
.list{{flex:1;display:flex;flex-direction:column;justify-content:center;min-height:0}}
.spine-wrap{{position:relative;display:flex;flex-direction:column;gap:15px}}
.spine-wrap:not(.single)::before{{content:"";position:absolute;left:58px;top:70px;bottom:70px;width:4px;border-radius:2px;background:linear-gradient(180deg,{hex_rgba(t['primary'],0.45)},{hex_rgba(t['border'],0.95)});z-index:0}}
.row{{position:relative;z-index:1;display:flex;align-items:center;gap:22px;padding:10px 22px 10px 12px;border-radius:999px 22px 22px 999px;background:linear-gradient(90deg,{hex_rgba(t['text_light'],0.075)} 0%,rgba(255,255,255,.35) 52%,rgba(255,255,255,0) 100%)}}
.row.r1{{background:linear-gradient(90deg,{hex_rgba(t['primary'],0.165)} 0%,{hex_rgba(t['secondary'],0.065)} 50%,rgba(255,255,255,0) 100%)}}
.row.r2,.row.r3{{background:linear-gradient(90deg,{hex_rgba(t['primary'],0.095)} 0%,rgba(255,255,255,.45) 55%,rgba(255,255,255,0) 100%)}}
.badge{{flex:0 0 96px;width:96px;border-radius:48px 48px 30px 30px;background:#fff;box-shadow:0 6px 18px {hex_rgba(t['primary'],0.12)},0 0 0 1.5px {hex_rgba(t['border'],0.80)};display:flex;flex-direction:column;align-items:center;overflow:hidden}}
.row.r1 .badge{{box-shadow:0 8px 22px {hex_rgba(t['primary'],0.18)},0 0 0 2px {hex_rgba(t['primary'],0.28)}}}
.n{{width:96px;height:96px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-family:'Roboto Slab',serif;font-size:48px;font-weight:700;line-height:1;color:#fff;background:{muted_rank}}}
.n1{{background:linear-gradient(135deg,{t['primary']},{t['secondary']})}}
.n2,.n3{{background:{t['primary']}}}
.votes{{height:44px;width:100%;display:flex;align-items:center;justify-content:center;gap:5px;padding-bottom:2px;font-size:24px;font-weight:700;font-variant-numeric:tabular-nums;color:{t['text_dark']};background:#fff}}
.votes.zero{{color:{t['text_light']}}}
.votes.digits-3{{font-size:20px;gap:3px}}
.votes .ico{{width:24px;height:24px;flex:none}}
.votes.digits-3 .ico{{width:20px;height:20px}}
.rb{{flex:1;min-width:0}}
.rt{{font-family:'Roboto Slab',serif;font-weight:700;line-height:1.15;color:{t['text_dark']};display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}}
.ra{{font-size:25px;font-weight:600;line-height:1.24;color:{t['secondary']};margin-top:6px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
.empty{{margin:auto;text-align:center;font-family:'Roboto Slab',serif;font-size:40px;line-height:1.35}}"""

    inner = (
        f'<div class="eyebrow"><img src="{logo}"><span>{html.escape(eyebrow_label)}</span></div>'
        f'<div class="h"><em>Hottest</em> neuromorphic<br>papers of the week</div>'
        f'<div class="d">{sub_html}</div>'
        f'<div class="list">{body}</div>'
    )
    return slide_page(inner, t, css)


def entry_slide(it: dict, total: int, data: dict, t: dict) -> str:
    """Paper spotlight slide optimized for comfortable silent reading on LinkedIn."""
    title = clean(it.get("title")) or "Untitled paper"
    tsize = 68 if len(title) <= 58 else (60 if len(title) <= 88 else 54)
    authors = fit_authors(it, max_chars=148, max_names=10)
    lic = it.get("license_display") or ""
    status = (it.get("status") or "").lower()
    arxiv_id = clean(it.get("arxiv_id") or "")
    _, disc_chan, _ = channel_copy(data)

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

    dot_items = []
    for i in range(1, total + 1):
        cls = "on" if i == it["rank"] else ""
        dot_items.append(f'<i class="{cls}"></i>')
    dots = "".join(dot_items)

    abstract = short_abstract(it.get("abstract", ""), 210)
    authors_html = f'<div class="authors">{html.escape(authors)}</div>' if authors else ""
    abstract_html = f'<div class="abstract">{html.escape(abstract)}</div>' if abstract else ""

    foot_parts = ["Open Neuromorphic"]
    win_str = fmt_window(data)
    if win_str:
        foot_parts.append(win_str)
    if arxiv_id:
        foot_parts.append(f"arXiv:{arxiv_id}")
    foot_meta = " · ".join(foot_parts)

    css = f""".main{{flex:1;display:flex;flex-direction:column;justify-content:center;padding:0 20px}}
.rank{{font-family:'Roboto Slab',serif;font-weight:700;font-size:148px;line-height:1;background:linear-gradient(135deg,{t['primary']},{t['secondary']});-webkit-background-clip:text;color:transparent}}
.rank small{{font-size:46px;margin-left:6px}}
.title{{font-family:'Roboto Slab',serif;font-weight:700;font-size:{tsize}px;line-height:1.14;color:{t['text_dark']};margin:16px 0 18px;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}}
.authors{{font-size:42px;line-height:1.25;color:{t['secondary']};font-weight:600;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}}
.head{{display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap}}
.chips{{display:flex;gap:10px;flex-wrap:wrap;justify-content:flex-end}}
.chip{{display:inline-flex;align-items:center;gap:7px;font-size:28px;font-weight:600;color:{t['secondary']};border:2.5px solid {t['secondary']};border-radius:999px;padding:4px 16px}}
.chip .ico{{width:24px;height:24px;flex:none}}
.chip-live{{color:{t['primary']};border-color:{t['primary']}}}
.abstract{{font-size:33px;line-height:1.38;color:{t['text_dark']};margin-top:24px;padding-left:20px;border-left:5px solid {t['accent']};display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}}
.stats{{display:flex;gap:30px;margin-top:26px;font-size:40px;font-weight:700;color:{t['text_dark']};flex-wrap:wrap}}
.stat{{display:flex;align-items:center;gap:10px}}.stat .ico{{width:36px;height:36px}}.stat.muted{{color:{t['text_light']};font-weight:600}}
.dots{{display:flex;gap:14px;justify-content:center;margin-top:14px}}
.dots i{{width:14px;height:14px;border-radius:50%;background:{t['border']}}}.dots i.on{{background:{t['primary']};width:40px;border-radius:7px}}
.foot-meta{{margin-top:10px;text-align:center;font-size:23px;font-weight:500;color:{t['text_light']}}}"""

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
    """Mobile-first LinkedIn Discord callout."""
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

    css = f""".main{{flex:1;display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center;padding:0 24px}}
.olog{{width:132px;height:132px}}
.oname{{font-size:40px;font-weight:700;color:{t['text_dark']};margin:8px 0 26px}}
.big{{font-family:'Roboto Slab',serif;font-weight:700;font-size:62px;line-height:1.1;color:{t['text_dark']};max-width:820px;margin-bottom:32px}}
.steps{{width:100%;max-width:820px;display:flex;flex-direction:column;gap:18px;margin-bottom:36px;text-align:left}}
.step{{display:flex;align-items:center;gap:22px;padding:18px 26px 18px 16px;border-radius:999px 26px 26px 999px;background:linear-gradient(90deg,{hex_rgba(t['primary'],0.13)} 0%,{hex_rgba(t['secondary'],0.05)} 65%,rgba(255,255,255,0) 100%)}}
.s-ico{{flex:0 0 84px;width:84px;height:84px;border-radius:50%;background:#fff;box-shadow:0 6px 18px {hex_rgba(t['primary'],0.14)},0 0 0 1.5px {hex_rgba(t['border'],0.85)};display:flex;align-items:center;justify-content:center;color:{t['primary']}}}
.s-ico .ico{{width:42px;height:42px}}
.s-title{{font-family:'Roboto Slab',serif;font-weight:700;font-size:32px;line-height:1.18;color:{t['text_dark']}}}
.s-desc{{font-size:25px;line-height:1.35;color:{t['text']};margin-top:4px}}
.s-desc .ico{{width:24px;height:24px;vertical-align:-4px;display:inline-block;margin:0 2px}}
.link{{font-size:40px;font-weight:700;color:#fff;padding:20px 44px;border-radius:999px;background:linear-gradient(120deg,{t['primary']},{t['secondary']});box-shadow:0 12px 30px {hex_rgba(t['primary'],0.28)}}}
.foot{{margin-top:20px;font-size:28px;font-weight:500;color:{t['text_light']}}}"""

    inner = f"""<div class="main">
<img class="olog" src="{logo}"><div class="oname">Open Neuromorphic</div>
<div class="big">Spotlight the best neuromorphic research</div>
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
