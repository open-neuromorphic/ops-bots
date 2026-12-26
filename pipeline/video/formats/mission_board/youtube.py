"""YouTube Shorts 9:16 (1080x1920) dark-mode Mission Board slide templates (~50s)."""
from __future__ import annotations

import html

from pipeline.video.formats.mission_board.linkedin import (
    BG_BASE,
    BODY_SLATE,
    COBALT,
    CORAL,
    GOLD,
    INK,
    MUTED_META,
    SAGE,
    SUB_INK,
    TEAL,
    _RANK_ACCENTS,
    _build_entry_chips,
    _build_intro_tags,
    _fmt_issue_date,
    _tag_color,
    _tier_meta,
)
from pipeline.video.slides_common import (
    BUBBLE,
    CODE_REPO,
    ISSUE_OPEN,
    PEOPLE,
    TAG_SPARK,
    TOP_N,
    asset_uri,
    clean,
    fmt_relative_age,
    fonts_css,
    hex_rgba,
    plural,
    short_abstract,
)

NAME = "youtube"
WIDTH = 1080
HEIGHT = 1920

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

_BG_GEOMETRY_SVG = (
    '<svg class="bg-net" viewBox="0 0 1080 1920" preserveAspectRatio="none" aria-hidden="true">'
    '<defs><pattern id="bp-dots-yt" width="48" height="48" patternUnits="userSpaceOnUse">'
    '<circle cx="2" cy="2" r="1.2" fill="rgba(224,183,88,0.10)"/>'
    '</pattern></defs>'
    '<rect width="1080" height="1920" fill="url(#bp-dots-yt)"/>'
    '<g fill="none" stroke-width="1.6" stroke-linecap="square">'
    '<path d="M840 0 L840 132 L924 132 L924 224 L1080 224" stroke="rgba(223,120,71,0.16)"/>'
    '<path d="M760 66 L880 66 L880 176 L1012 176" stroke="rgba(224,183,88,0.11)"/>'
    '<path d="M0 1540 L144 1540 L144 1660 L260 1660 L260 1920" stroke="rgba(100,181,182,0.14)"/>'
    '<path d="M64 1460 L64 1600 L196 1600 L196 1760" stroke="rgba(132,168,120,0.11)"/>'
    '</g>'
    '<g>'
    '<circle cx="924" cy="132" r="5.5" fill="#df7847" opacity="0.32"/>'
    '<circle cx="880" cy="176" r="4.5" fill="#e0b758" opacity="0.28"/>'
    '<rect x="918" y="218" width="12" height="12" rx="2" fill="#df7847" opacity="0.20"/>'
    '<circle cx="144" cy="1540" r="5.5" fill="#64b5b6" opacity="0.30"/>'
    '<circle cx="196" cy="1600" r="4.5" fill="#84a878" opacity="0.28"/>'
    '<rect x="254" y="1654" width="12" height="12" rx="2" fill="#64b5b6" opacity="0.20"/>'
    '</g>'
    '</svg>'
)


def slide_duration_for(stem: str) -> float:
    if stem.startswith("00_"):
        return DUR["intro"]
    if stem.startswith("99_"):
        return DUR["cta"]
    return DUR["entry"]


def _entry_cta_variant(it: dict, rank: int, total: int) -> tuple[str, str, str, str]:
    is_starter_tagged = bool(it.get("has_good_first_issue") or it.get("has_help_wanted"))
    if is_starter_tagged:
        return (
            ISSUE_OPEN,
            "sage",
            "Tagged for community contributors",
            "Direct issue link & Mission Board in description",
        )
    variants = [
        (
            PEOPLE,
            "warm",
            "Signal-boosting ONM Collaboration Network",
            "Follow development on GitHub · Link in description",
        ),
        (
            CODE_REPO,
            "gold",
            "Looking for starter tasks?",
            "Check good first issue tags on the Mission Board",
        ),
        (
            BUBBLE,
            "teal",
            "Discuss open neuromorphic tooling",
            "Join the Open Neuromorphic Discord community",
        ),
        (
            CODE_REPO,
            "cobalt",
            "Want your project highlighted?",
            "Join the ONM Collaboration Network · open-neuromorphic.org",
        ),
    ]
    return variants[(max(1, rank) - 1) % len(variants)]


def slide_page(inner: str, t: dict, extra_css: str = "", safe_class: str = "") -> str:
    logo = asset_uri("ONM-logo.png")
    wm_top = int(HEIGHT * 0.27)
    safe_cls = f"safe {safe_class}".strip()
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
{fonts_css()}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{width:{WIDTH}px;height:{HEIGHT}px;font-family:Inter,sans-serif;color:{BODY_SLATE};overflow:hidden;background:{BG_BASE};background-image:radial-gradient(ellipse 72% 48% at 82% 14%,rgba(223,120,71,.24),transparent 68%),radial-gradient(ellipse 68% 52% at 14% 86%,rgba(64,136,124,.22),transparent 70%),radial-gradient(ellipse 95% 95% at 50% 50%,transparent 55%,rgba(8,6,14,.62) 100%)}}
.bg-net{{position:absolute;inset:0;width:{WIDTH}px;height:{HEIGHT}px;pointer-events:none;z-index:0}}
.band{{position:absolute;left:0;right:0;height:8px;background:linear-gradient(90deg,{CORAL} 0%,{GOLD} 32%,{SAGE} 66%,{TEAL} 100%);opacity:.92;z-index:3}}
.band.top{{top:0}}
.band.bottom{{bottom:0}}
.watermark{{position:absolute;width:720px;right:-210px;top:{wm_top}px;opacity:.038;transform:rotate(-15deg);filter:brightness(1.4);z-index:1}}
.safe{{position:absolute;top:{SAFE_TOP}px;left:{SAFE_LEFT}px;right:{SAFE_RIGHT}px;height:{SAFE_HEIGHT}px;display:flex;flex-direction:column;z-index:2}}
.ico{{width:36px;height:36px}}
{extra_css}
</style></head><body>
{_BG_GEOMETRY_SVG}
<div class="band top"></div><div class="band bottom"></div><img class="watermark" src="{logo}">
<div class="{safe_cls}">{inner}</div></body></html>"""


def intro_slide(data: dict, items: list, t: dict) -> str:
    logo = asset_uri("ONM-logo.png")
    date_str = _fmt_issue_date(data)
    count = len(items)
    meta_parts = []
    if date_str:
        meta_parts.append(html.escape(date_str))
    if count:
        meta_parts.append(f"{ISSUE_OPEN} {plural(count, 'Open Issue')}")
    meta_html = f'<div class="dateline">{" · ".join(meta_parts)}</div>' if meta_parts else ""

    rows = []
    for it in items:
        rank = int(it.get("rank") or 0)
        accent = _RANK_ACCENTS.get(rank, TEAL)
        short_badge, _, tier_color = _tier_meta(it)
        project = clean(it.get("project_name")) or clean(it.get("repo")) or "Project"
        repo = clean(it.get("repo"))
        title = clean(it.get("title")) or "Untitled issue"
        size = 40 if len(title) <= 50 else (36 if len(title) <= 82 else 33)
        tags = _build_intro_tags(it, max_tags=2)
        cn_html = '<span class="cn-chip">Collab Network</span>' if it.get("is_collab_network") else ""
        tags_html = cn_html + "".join(
            f'<span class="mini-tag" style="color:{_tag_color(tg)};border-color:{hex_rgba(_tag_color(tg),0.52)};background:rgba(16,15,24,0.62)">{html.escape(tg)}</span>'
            for tg in tags
        )
        badge_cls = "pbadge compact-b" if len(short_badge) >= 6 else "pbadge"
        rows.append(
            f'<div class="row r{rank}" style="--accent:{accent}">'
            f'<div class="idx"><div class="num">{rank:02d}</div>'
            f'<div class="{badge_cls}" style="color:{tier_color};background:rgba(16,15,24,0.72);border-color:{hex_rgba(tier_color,0.62)}">{html.escape(short_badge)}</div></div>'
            f'<div class="rb">'
            f'<div class="proj-line"><span class="pname">{html.escape(project)}</span><span class="prepo">{html.escape(repo)}#{int(it.get("number") or 0)}</span></div>'
            f'<div class="rt" style="font-size:{size}px">{html.escape(title)}</div>'
            + (f'<div class="trow">{tags_html}</div>' if tags_html else "")
            + f'</div></div>'
        )

    if rows:
        list_cls = "list" if len(rows) >= 4 else "list compact"
        body = f'<div class="{list_cls}">{"".join(rows)}</div>'
    else:
        body = (
            '<div class="list empty-wrap"><div class="empty">'
            'No open issues matched this week’s Mission Board scan.<br>'
            'Tag issues <em>good first issue</em> or <em>help wanted</em>!'
            '</div></div>'
        )

    css = f"""
.mast{{flex:none;padding:20px 0 38px}}
.topbar{{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:20px}}
.eyebrow{{display:flex;align-items:center;gap:10px;font-size:23px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:{GOLD}}}
.eyebrow img{{width:32px;height:32px;filter:brightness(1.18) drop-shadow(0 2px 10px rgba(224,183,88,.34))}}
.dateline{{display:flex;align-items:center;gap:6px;font-size:23px;font-weight:600;letter-spacing:.02em;color:{MUTED_META};white-space:nowrap}}
.dateline .ico{{width:23px;height:23px;flex:none;color:{CORAL}}}
.h{{font-family:'Roboto Slab',serif;font-weight:700;font-size:74px;line-height:1.06;letter-spacing:-.022em;color:{INK}}}
.h em{{font-style:normal;background:linear-gradient(120deg,{CORAL} 0%,{GOLD} 100%);-webkit-background-clip:text;color:transparent}}
.list{{flex:1;display:flex;flex-direction:column;gap:16px;min-height:0}}
.list.compact{{justify-content:flex-start;gap:24px;padding-top:12px}}
.list.empty-wrap{{justify-content:center}}
.row{{position:relative;flex:1;display:flex;align-items:center;gap:18px;padding:12px {RIGHT_RAIL_PAD}px 12px 20px;border-radius:18px;background:linear-gradient(90deg,rgba(255,255,255,.046) 0%,rgba(255,255,255,.014) 100%);border:1px solid rgba(255,255,255,.07)}}
.list.compact .row{{flex:0 0 auto;padding:24px {RIGHT_RAIL_PAD}px 24px 22px}}
.row.r1{{background:linear-gradient(90deg,{hex_rgba(CORAL,0.145)} 0%,{hex_rgba(GOLD,0.060)} 62%,rgba(255,255,255,.020) 100%);border-color:{hex_rgba(CORAL,0.22)}}}
.row::before{{content:"";position:absolute;left:0;top:16px;bottom:16px;width:4px;border-radius:2px;background:var(--accent)}}
.idx{{flex:0 0 94px;width:94px;display:flex;flex-direction:column;align-items:center;justify-content:center}}
.num{{font-family:'Roboto Slab',serif;font-weight:700;font-size:52px;line-height:.94;letter-spacing:-.03em;font-variant-numeric:tabular-nums;color:var(--accent)}}
.pbadge{{margin-top:10px;height:34px;min-width:80px;padding:0 9px;border-radius:999px;border:1px solid;display:inline-flex;align-items:center;justify-content:center;font-size:18px;font-weight:800;letter-spacing:.05em;white-space:nowrap}}
.pbadge.compact-b{{font-size:15px;padding:0 6px}}
.rb{{flex:1;min-width:0;display:flex;flex-direction:column;gap:8px}}
.proj-line{{display:flex;align-items:center;gap:12px;min-width:0;overflow:hidden}}
.pname{{font-size:27px;font-weight:700;color:{GOLD};white-space:nowrap}}
.prepo{{font-size:22px;font-weight:500;color:{MUTED_META};white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.rt{{font-family:Inter,sans-serif;font-weight:700;line-height:1.15;letter-spacing:-.018em;color:{INK};overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
.trow{{display:flex;gap:8px;flex-wrap:wrap}}
.mini-tag{{font-size:20px;font-weight:600;padding:3px 13px;border-radius:999px;border:1px solid}}
.cn-chip{{font-size:19px;font-weight:700;padding:3px 13px;border-radius:999px;color:{GOLD};border:1px solid {hex_rgba(GOLD,0.42)};background:{hex_rgba(GOLD,0.12)};letter-spacing:.02em}}
.empty{{text-align:center;font-family:'Roboto Slab',serif;font-size:42px;line-height:1.35;color:{INK}}}
.empty em{{font-style:normal;color:{GOLD}}}"""

    inner = (
        f'<div class="mast">'
        f'<div class="topbar"><div class="eyebrow"><img src="{logo}"><span>Open Neuromorphic · Ecosystem Pulse</span></div>{meta_html}</div>'
        f'<div class="h">Active work across the<br><em>neuromorphic</em> ecosystem</div>'
        f'</div>'
        f'{body}'
    )
    return slide_page(inner, t, css, safe_class="safe-intro")


def entry_slide(it: dict, total: int, data: dict, t: dict) -> str:
    rank = int(it.get("rank") or 1)
    title = clean(it.get("title")) or "Untitled issue"
    tsize = 68 if len(title) <= 48 else (60 if len(title) <= 82 else 52)
    _, full_badge, tier_color = _tier_meta(it)
    project = clean(it.get("project_name")) or clean(it.get("repo")) or "Project"
    repo = clean(it.get("repo"))
    number = int(it.get("number") or 0)
    lang = clean(it.get("repo_language"))
    proj_desc = short_abstract(it.get("project_description") or "", 170)
    summary = short_abstract(it.get("summary") or proj_desc, 300)

    chips = _build_entry_chips(it, lang)

    tags = _build_intro_tags(it, max_tags=3)
    age_str = fmt_relative_age(it.get("created_at"), data.get("generated_at"))
    comments = int(it.get("comments_count") or 0)
    assignees = int(it.get("assignee_count") or 0)

    meta_pills = []
    for tg in tags:
        col = _tag_color(tg)
        meta_pills.append(
            f'<span class="pill" style="color:{col};border-color:{hex_rgba(col,0.55)};background:rgba(16,15,24,0.68)">{TAG_SPARK}{html.escape(tg)}</span>'
        )
    if age_str:
        meta_pills.append(f'<span class="pill pill-neutral">Opened {html.escape(age_str)}</span>')
    if assignees == 0:
        meta_pills.append('<span class="pill pill-open">Unclaimed</span>')
    if comments > 0:
        meta_pills.append(f'<span class="pill pill-neutral">{BUBBLE}{plural(comments, "comment")}</span>')

    if it.get("is_collab_network"):
        meta_pills.insert(0, '<span class="pill pill-cn">Collab Network Partner</span>')

    cta_icon, cta_tone, cta_head, cta_sub = _entry_cta_variant(it, rank, total)
    dots = "".join(f'<i class="{"on" if i == rank else ""}"></i>' for i in range(1, total + 1))
    foot_meta = f"ONM Ecosystem Pulse · {repo}#{number}"

    css = f""".main{{flex:1;display:flex;flex-direction:column;justify-content:flex-start;padding:18px 0 0}}
.head{{display:flex;align-items:center;justify-content:space-between;gap:14px;min-height:134px;flex-wrap:wrap}}
.rank{{font-family:'Roboto Slab',serif;font-weight:700;font-size:150px;line-height:1;letter-spacing:-.02em;background:linear-gradient(135deg,{CORAL} 0%,{GOLD} 55%,{SAGE} 100%);-webkit-background-clip:text;color:transparent}}
.rank small{{font-size:48px;font-weight:500;margin-left:6px;color:{MUTED_META};-webkit-text-fill-color:{MUTED_META}}}
.chips{{display:flex;gap:10px;flex-wrap:wrap;justify-content:flex-end}}
.chip{{display:inline-flex;align-items:center;gap:8px;font-size:26px;font-weight:700;letter-spacing:.03em;border:2px solid;border-radius:999px;padding:9px 21px;background:rgba(16,15,24,0.72);box-shadow:0 4px 18px rgba(0,0,0,0.30)}}
.chip .ico{{width:24px;height:24px;flex:none}}
.chip-lang{{color:{SUB_INK};border-color:rgba(255,255,255,.26);background:rgba(16,15,24,0.68)}}
.proj-banner{{display:inline-flex;align-items:center;gap:14px;margin:20px 0 18px;padding:13px 24px;border-radius:16px;background:rgba(223,120,71,.11);border:1px solid rgba(224,183,88,.28);max-width:100%;align-self:flex-start}}
.proj-banner .ico{{width:30px;height:30px;color:{GOLD};flex:none}}
.pb-name{{font-size:34px;font-weight:700;color:{INK};white-space:nowrap}}
.pb-repo{{font-size:26px;font-weight:500;color:{GOLD};white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.title{{font-family:'Roboto Slab',serif;font-weight:700;font-size:{tsize}px;line-height:1.14;letter-spacing:-.015em;color:{INK};margin:0 0 14px;overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}}
.pdesc{{font-size:34px;font-weight:500;line-height:1.28;color:{MUTED_META};display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
.lower{{margin-top:24px;padding-right:{RIGHT_RAIL_PAD}px}}
.summary-card{{position:relative;padding:24px 28px 24px 32px;border-radius:18px;background:rgba(255,255,255,.034);border:1px solid rgba(255,255,255,.08)}}
.summary-card::before{{content:"";position:absolute;left:0;top:18px;bottom:18px;width:4px;border-radius:2px;background:linear-gradient(180deg,{CORAL} 0%,{GOLD} 55%,{TEAL} 100%)}}
.summary{{font-size:37px;font-weight:400;line-height:1.40;color:{BODY_SLATE};display:-webkit-box;-webkit-line-clamp:7;-webkit-box-orient:vertical;overflow:hidden}}
.pills{{display:flex;gap:12px;margin-top:22px;flex-wrap:wrap}}
.pill{{display:inline-flex;align-items:center;gap:9px;font-size:28px;font-weight:600;padding:10px 22px;border-radius:999px;border:1px solid}}
.pill .ico{{width:24px;height:24px;flex:none}}
.pill-neutral{{color:{SUB_INK};border-color:rgba(255,255,255,.16);background:rgba(255,255,255,.05)}}
.pill-open{{color:{SAGE};border-color:{hex_rgba(SAGE,0.40)};background:{hex_rgba(SAGE,0.12)}}}
.pill-cn{{color:{GOLD};border-color:{hex_rgba(GOLD,0.42)};background:{hex_rgba(GOLD,0.12)};font-weight:700}}
.foot-block{{margin-top:auto;padding-top:18px;padding-right:{RIGHT_RAIL_PAD}px}}
.slide-cta{{display:flex;align-items:center;gap:20px;padding:20px 26px;margin-bottom:20px;border-radius:18px;background:linear-gradient(90deg,rgba(223,120,71,.11) 0%,rgba(224,183,88,.055) 60%,rgba(255,255,255,.020) 100%);border:1px solid rgba(255,255,255,.10)}}
.c-ico{{flex:0 0 64px;width:64px;height:64px;border-radius:50%;display:flex;align-items:center;justify-content:center}}
.c-ico.sage{{background:rgba(132,168,120,.18);border:1.5px solid rgba(132,168,120,.40);color:{SAGE}}}
.c-ico.teal{{background:rgba(100,181,182,.16);border:1.5px solid rgba(100,181,182,.36);color:{TEAL}}}
.c-ico.gold{{background:rgba(224,183,88,.18);border:1.5px solid rgba(224,183,88,.40);color:{GOLD}}}
.c-ico.cobalt{{background:rgba(99,150,196,.18);border:1.5px solid rgba(99,150,196,.38);color:{COBALT}}}
.c-ico.warm{{background:rgba(223,120,71,.18);border:1.5px solid rgba(223,120,71,.36);color:{CORAL}}}
.c-ico .ico{{width:34px;height:34px}}
.c-txt{{flex:1;min-width:0}}
.c-head{{font-family:Inter,sans-serif;font-weight:700;font-size:35px;line-height:1.18;letter-spacing:-.012em;color:{INK}}}
.c-sub{{font-size:30px;font-weight:500;line-height:1.28;color:{SUB_INK};margin-top:6px}}
.foot-row{{display:flex;align-items:center;justify-content:space-between;gap:16px}}
.foot-meta{{font-size:26px;font-weight:500;color:{MUTED_META};white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.dots{{display:flex;gap:10px;align-items:center;flex:none}}
.dots i{{width:13px;height:13px;border-radius:50%;background:rgba(255,255,255,.18)}}.dots i.on{{background:{CORAL};width:38px;border-radius:7px}}"""

    pdesc_html = f'<div class="pdesc">{html.escape(proj_desc)}</div>' if proj_desc and proj_desc != summary else ""
    summary_html = f'<div class="summary-card"><div class="summary">{html.escape(summary)}</div></div>' if summary else ""

    return slide_page(
        f"""<div class="main">
<div class="head"><div class="rank">#{rank}<small>/ {total}</small></div><div class="chips">{''.join(chips)}</div></div>
<div class="proj-banner">{CODE_REPO}<span class="pb-name">{html.escape(project)}</span><span class="pb-repo">{html.escape(repo)}#{number}</span></div>
<div class="title">{html.escape(title)}</div>
{pdesc_html}
<div class="lower">{summary_html}
<div class="pills">{''.join(meta_pills)}</div>
</div></div>
<div class="foot-block">
<div class="slide-cta"><div class="c-ico {cta_tone}">{cta_icon}</div><div class="c-txt"><div class="c-head">{html.escape(cta_head)}</div><div class="c-sub">{html.escape(cta_sub)}</div></div></div>
<div class="foot-row"><div class="foot-meta">{html.escape(foot_meta)}</div><div class="dots">{dots}</div></div>
</div>""",
        t,
        css,
    )


def cta_slide(data: dict, t: dict, discord_url: str) -> str:
    short = discord_url.replace("https://", "")
    logo = asset_uri("ONM-logo.png")

    css = f"""
.safe.safe-cta{{left:{CTA_SIDE_MARGIN}px;right:{CTA_SIDE_MARGIN}px}}
.main{{flex:1;display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center;padding:0}}
.olog{{width:168px;height:168px;filter:brightness(1.16) drop-shadow(0 8px 26px rgba(223,120,71,.30))}}
.oname{{font-size:54px;font-weight:700;letter-spacing:-.015em;color:{INK};margin:14px 0 32px}}
.big{{font-family:'Roboto Slab',serif;font-weight:700;font-size:76px;line-height:1.08;letter-spacing:-.02em;color:{INK};max-width:880px;margin-bottom:44px}}
.big em{{font-style:normal;background:linear-gradient(120deg,{CORAL} 0%,{GOLD} 100%);-webkit-background-clip:text;color:transparent}}
.steps{{width:100%;display:flex;flex-direction:column;gap:26px;margin-bottom:46px;text-align:left}}
.step{{display:flex;align-items:center;gap:24px;padding:30px 34px;border-radius:24px;background:rgba(255,255,255,.046);border:1.5px solid rgba(255,255,255,.10);box-shadow:0 14px 32px rgba(0,0,0,.24)}}
.s-ico{{flex:0 0 92px;width:92px;height:92px;border-radius:50%;display:flex;align-items:center;justify-content:center}}
.s-ico.open{{background:rgba(223,120,71,.18);border:1.5px solid rgba(223,120,71,.42);color:{CORAL}}}
.s-ico.code{{background:rgba(224,183,88,.16);border:1.5px solid rgba(224,183,88,.40);color:{GOLD}}}
.s-ico .ico{{width:46px;height:46px}}
.s-title{{font-family:Inter,sans-serif;font-weight:700;font-size:40px;line-height:1.18;letter-spacing:-.015em;color:{INK}}}
.s-desc{{font-size:32px;font-weight:500;line-height:1.34;color:{SUB_INK};margin-top:8px}}
.link{{width:100%;font-size:36px;font-weight:700;letter-spacing:-.01em;color:#ffffff;padding:26px 32px;border-radius:999px;background:linear-gradient(120deg,#7a341b 0%,#532d48 52%,#1c5658 100%);border:2px solid rgba(224,183,88,.55);text-shadow:0 2px 6px rgba(0,0,0,.35);box-shadow:0 16px 38px rgba(0,0,0,.40)}}
.foot{{margin-top:28px;font-size:33px;font-weight:600;letter-spacing:-.005em;color:{GOLD}}}
.subfoot{{margin-top:12px;font-size:29px;font-weight:500;color:{SUB_INK}}}"""

    inner = f"""<div class="main">
<img class="olog" src="{logo}"><div class="oname">Open Neuromorphic</div>
<div class="big">Signal-boosting open<br><em>neuromorphic</em> tooling</div>
<div class="steps">
  <div class="step"><div class="s-ico open">{ISSUE_OPEN}</div><div><div class="s-title">Explore the Mission Board</div><div class="s-desc">Follow active partner projects &amp; look for <strong>good first issue</strong> / <strong>help wanted</strong> tasks.</div></div></div>
  <div class="step"><div class="s-ico code">{CODE_REPO}</div><div><div class="s-title">Highlight Your Project</div><div class="s-desc">Join the <strong>ONM Collaboration Network</strong> on Discord &amp; tag starter issues to get featured.</div></div></div>
</div>
<div class="link">Mission Board &amp; project links in description</div>
<div class="foot">open-neuromorphic.org · {html.escape(short)}</div>
<div class="subfoot">Like &amp; Subscribe to support open-source neuromorphics</div></div>"""
    return slide_page(inner, t, css, safe_class="safe-cta")


def build_slides(
    data: dict,
    theme: dict,
    discord_url: str,
    force_rerank: bool = False,
    include_cta: bool = True,
) -> list[tuple[str, str, float]]:
    items = list(data.get("items") or [])[: int(data.get("limit") or TOP_N)]
    for idx, it in enumerate(items, start=1):
        it.setdefault("rank", idx)
    specs: list[tuple[str, str, float]] = [
        ("00_intro", intro_slide(data, items, theme), DUR["intro"]),
        *[(f"{int(it.get('rank') or i):02d}_issue", entry_slide(it, len(items), data, theme), DUR["entry"]) for i, it in enumerate(items, start=1)],
    ]
    if include_cta:
        specs.append(("99_cta", cta_slide(data, theme, discord_url=discord_url), DUR["cta"]))
    return specs
