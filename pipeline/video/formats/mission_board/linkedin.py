"""LinkedIn 4:5 (1080x1350) dark-mode Mission Board slide templates (~50s)."""
from __future__ import annotations

import html
from datetime import datetime

from pipeline.video.slides_common import (
    BUBBLE,
    CODE_REPO,
    ISSUE_OPEN,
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

NAME = "linkedin"
WIDTH = 1080
HEIGHT = 1350
SAFE_TOP = 36
SAFE_BOTTOM = 94
SAFE_X = 36
SAFE_HEIGHT = HEIGHT - SAFE_TOP - SAFE_BOTTOM

# Total stitched duration with XFADE_S = 0.50 across 7 slides:
# 6.5 + 5*8.0 + 6.5 - 6*0.50 = 50.0s
DUR = {"intro": 6.5, "entry": 8.0, "cta": 6.5}

BG_BASE = "#13121a"
INK = "#f5f4f7"
SUB_INK = "#e1dfea"
BODY_SLATE = "#cfd0dd"
MUTED_META = "#9a9bb0"

TEAL = "#64b5b6"
CORAL = "#df7847"
GOLD = "#e0b758"
PLUM = "#b07eb2"
COBALT = "#6396c4"
SAGE = "#84a878"

_RANK_ACCENTS = {
    1: CORAL,
    2: GOLD,
    3: SAGE,
    4: TEAL,
    5: COBALT,
}

_TIER_STYLE = {
    "good_first_and_help_wanted": ("GFI+HW", "Good First + Help", "#70dedf"),
    "good_first_issue": ("GFI", "Good First Issue", "#9cd18e"),
    "help_wanted": ("HELP", "Help Wanted", "#f5a66c"),
    "new_issue": ("ACTIVE", "Recent Activity", "#84bdf2"),
    "community_open": ("OPEN", "Open Issue", "#c799c9"),
}

_BG_GEOMETRY_SVG = (
    '<svg class="bg-net" viewBox="0 0 1080 1350" preserveAspectRatio="none" aria-hidden="true">'
    '<defs><pattern id="bp-dots" width="44" height="44" patternUnits="userSpaceOnUse">'
    '<circle cx="2" cy="2" r="1.15" fill="rgba(224,183,88,0.10)"/>'
    '</pattern></defs>'
    '<rect width="1080" height="1350" fill="url(#bp-dots)"/>'
    '<g fill="none" stroke-width="1.6" stroke-linecap="square">'
    '<path d="M840 0 L840 108 L924 108 L924 188 L1080 188" stroke="rgba(223,120,71,0.16)"/>'
    '<path d="M760 54 L880 54 L880 144 L1012 144" stroke="rgba(224,183,88,0.11)"/>'
    '<path d="M0 1120 L144 1120 L144 1212 L248 1212 L248 1350" stroke="rgba(100,181,182,0.14)"/>'
    '<path d="M64 1044 L64 1168 L192 1168 L192 1280" stroke="rgba(132,168,120,0.11)"/>'
    '</g>'
    '<g>'
    '<circle cx="924" cy="108" r="5" fill="#df7847" opacity="0.32"/>'
    '<circle cx="880" cy="144" r="4" fill="#e0b758" opacity="0.28"/>'
    '<rect x="918" y="182" width="12" height="12" rx="2" fill="#df7847" opacity="0.20"/>'
    '<circle cx="144" cy="1120" r="5" fill="#64b5b6" opacity="0.30"/>'
    '<circle cx="192" cy="1168" r="4" fill="#84a878" opacity="0.28"/>'
    '<rect x="242" y="1206" width="12" height="12" rx="2" fill="#64b5b6" opacity="0.20"/>'
    '</g>'
    '</svg>'
)


def slide_duration_for(stem: str) -> float:
    if stem.startswith("00_"):
        return DUR["intro"]
    if stem.startswith("99_"):
        return DUR["cta"]
    return DUR["entry"]


def _fmt_issue_date(data: dict) -> str:
    ts = (data.get("window") or {}).get("end_utc") or data.get("generated_at") or ""
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return f"{dt:%b} {dt.day}, {dt:%Y}"
    except (ValueError, TypeError):
        return ""


def _tier_meta(it: dict) -> tuple[str, str, str]:
    tier = str(it.get("priority_tier") or "community_open")
    badge_text = str(it.get("priority_badge") or "").strip()
    if tier == "new_issue":
        if "week" in badge_text.lower():
            return "NEW", badge_text or "Active This Week", "#70dedf"
        return "ACTIVE", badge_text or "Recent Activity", "#84bdf2"
    short_b, full_b, col = _TIER_STYLE.get(tier, _TIER_STYLE["community_open"])
    return short_b, badge_text or full_b, col


def _tag_color(tag: str) -> str:
    low = tag.lower()
    if "good first" in low:
        return "#9cd18e"
    if "help wanted" in low:
        return "#f5a66c"
    if "bug" in low:
        return "#f08c8c"
    if "doc" in low:
        return "#84bdf2"
    if "test" in low:
        return "#e8c874"
    return "#70dedf"


def _build_intro_tags(it: dict, max_tags: int = 3) -> list[str]:
    tags: list[str] = []
    if it.get("has_good_first_issue"):
        tags.append("good first issue")
    if it.get("has_help_wanted"):
        tags.append("help wanted")
    for raw in it.get("display_tags") or []:
        t = str(raw).strip()
        if t and t.lower() not in {x.lower() for x in tags}:
            tags.append(t)
        if len(tags) >= max_tags:
            break
    return tags[:max_tags]


def _build_entry_chips(it: dict, lang: str) -> list[str]:
    has_gfi = bool(it.get("has_good_first_issue"))
    has_hw = bool(it.get("has_help_wanted"))
    is_new = bool(it.get("is_new"))
    chips: list[str] = []
    if has_gfi or has_hw:
        if has_gfi:
            chips.append(
                f'<span class="chip" style="color:#9cd18e;border-color:{hex_rgba("#9cd18e", 0.65)}">'
                f'{ISSUE_OPEN}Good First Issue</span>'
            )
        if has_hw:
            chips.append(
                f'<span class="chip" style="color:#f5a66c;border-color:{hex_rgba("#f5a66c", 0.65)}">'
                f'{ISSUE_OPEN}Help Wanted</span>'
            )
        if is_new:
            chips.append(
                f'<span class="chip" style="color:#70dedf;border-color:{hex_rgba("#70dedf", 0.65)}">'
                f'New</span>'
            )
    else:
        _, full_badge, tier_color = _tier_meta(it)
        chips.append(
            f'<span class="chip" style="color:{tier_color};border-color:{hex_rgba(tier_color, 0.68)}">'
            f'{ISSUE_OPEN}{html.escape(full_badge)}</span>'
        )
    if lang:
        chips.append(f'<span class="chip chip-lang">{html.escape(lang)}</span>')
    return chips


def slide_page(inner: str, t: dict, extra_css: str = "", safe_class: str = "") -> str:
    logo = asset_uri("ONM-logo.png")
    wm_top = int(HEIGHT * 0.24)
    safe_cls = f"safe {safe_class}".strip()
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><style>
{fonts_css()}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{width:{WIDTH}px;height:{HEIGHT}px;font-family:Inter,sans-serif;color:{BODY_SLATE};overflow:hidden;background:{BG_BASE};background-image:radial-gradient(ellipse 72% 48% at 82% 14%,rgba(223,120,71,.24),transparent 68%),radial-gradient(ellipse 68% 52% at 14% 88%,rgba(64,136,124,.22),transparent 70%),radial-gradient(ellipse 95% 95% at 50% 50%,transparent 55%,rgba(8,6,14,.62) 100%)}}
.bg-net{{position:absolute;inset:0;width:{WIDTH}px;height:{HEIGHT}px;pointer-events:none;z-index:0}}
.band{{position:absolute;left:0;right:0;height:8px;background:linear-gradient(90deg,{CORAL} 0%,{GOLD} 32%,{SAGE} 66%,{TEAL} 100%);opacity:.92;z-index:3}}
.band.top{{top:0}}
.band.bottom{{bottom:0}}
.watermark{{position:absolute;width:720px;right:-210px;top:{wm_top}px;opacity:.038;transform:rotate(-15deg);filter:brightness(1.4);z-index:1}}
.safe{{position:absolute;top:{SAFE_TOP}px;left:{SAFE_X}px;right:{SAFE_X}px;height:{SAFE_HEIGHT}px;display:flex;flex-direction:column;z-index:2}}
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
        lang = clean(it.get("repo_language"))
        title = clean(it.get("title")) or "Untitled issue"
        size = 33 if len(title) <= 58 else (30 if len(title) <= 92 else 28)
        tags = _build_intro_tags(it, max_tags=3)

        lang_html = f'<span class="lang">{html.escape(lang)}</span>' if lang else ""
        cn_html = '<span class="cn-chip">Collab Network</span>' if it.get("is_collab_network") else ""
        tags_html = cn_html + "".join(
            f'<span class="mini-tag" style="color:{_tag_color(tg)};border-color:{hex_rgba(_tag_color(tg), 0.52)};background:rgba(16,15,24,0.62)">{html.escape(tg)}</span>'
            for tg in tags
        )
        badge_cls = "pbadge compact-b" if len(short_badge) >= 6 else "pbadge"
        rows.append(
            f'<div class="row r{rank}" style="--accent:{accent}">'
            f'<div class="idx"><div class="num">{rank:02d}</div>'
            f'<div class="{badge_cls}" style="color:{tier_color};background:rgba(16,15,24,0.72);border-color:{hex_rgba(tier_color, 0.62)}">{html.escape(short_badge)}</div></div>'
            f'<div class="rb">'
            f'<div class="proj-line"><span class="pname">{html.escape(project)}</span><span class="prepo">{html.escape(repo)}#{int(it.get("number") or 0)}</span>{lang_html}</div>'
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
.safe.safe-intro{{top:34px;bottom:66px;left:34px;right:34px;height:auto}}
.mast{{flex:none;margin-bottom:20px}}
.topbar{{display:flex;align-items:center;justify-content:space-between;gap:14px;margin-bottom:10px}}
.eyebrow{{display:flex;align-items:center;gap:10px;font-size:19px;font-weight:700;letter-spacing:.10em;text-transform:uppercase;color:{GOLD}}}
.eyebrow img{{width:28px;height:28px;filter:brightness(1.18) drop-shadow(0 2px 10px rgba(224,183,88,.34))}}
.dateline{{display:flex;align-items:center;gap:6px;font-size:19px;font-weight:600;letter-spacing:.03em;color:{MUTED_META};white-space:nowrap}}
.dateline .ico{{width:20px;height:20px;flex:none;color:{CORAL}}}
.h{{font-family:'Roboto Slab',serif;font-weight:700;font-size:46px;line-height:1.08;letter-spacing:-.02em;color:{INK}}}
.h em{{font-style:normal;background:linear-gradient(120deg,{CORAL} 0%,{GOLD} 100%);-webkit-background-clip:text;color:transparent}}
.list{{flex:1;display:flex;flex-direction:column;gap:15px;min-height:0}}
.list.compact{{justify-content:flex-start;gap:22px;padding-top:10px}}
.list.empty-wrap{{justify-content:center}}
.row{{position:relative;flex:1;display:flex;align-items:center;gap:16px;padding:12px 16px 12px 18px;border-radius:16px;background:linear-gradient(90deg,rgba(255,255,255,.046) 0%,rgba(255,255,255,.014) 100%);border:1px solid rgba(255,255,255,.07)}}
.list.compact .row{{flex:0 0 auto;padding:24px 18px 24px 22px}}
.row.r1{{background:linear-gradient(90deg,{hex_rgba(CORAL,0.145)} 0%,{hex_rgba(GOLD,0.060)} 62%,rgba(255,255,255,.020) 100%);border-color:{hex_rgba(CORAL,0.22)}}}
.row::before{{content:"";position:absolute;left:0;top:16px;bottom:16px;width:4px;border-radius:2px;background:var(--accent)}}
.idx{{flex:0 0 84px;width:84px;display:flex;flex-direction:column;align-items:center;justify-content:center}}
.num{{font-family:'Roboto Slab',serif;font-weight:700;font-size:40px;line-height:.94;letter-spacing:-.03em;font-variant-numeric:tabular-nums;color:var(--accent)}}
.pbadge{{margin-top:9px;height:28px;min-width:68px;padding:0 8px;border-radius:999px;border:1px solid;display:inline-flex;align-items:center;justify-content:center;font-size:15px;font-weight:800;letter-spacing:.05em;white-space:nowrap}}
.pbadge.compact-b{{font-size:13px;padding:0 6px}}
.rb{{flex:1;min-width:0;display:flex;flex-direction:column;gap:7px}}
.proj-line{{display:flex;align-items:center;gap:10px;min-width:0;overflow:hidden}}
.pname{{font-size:21px;font-weight:700;color:{GOLD};letter-spacing:.01em;white-space:nowrap}}
.prepo{{font-size:18px;font-weight:500;color:{MUTED_META};white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.lang{{margin-left:auto;flex:none;font-size:16px;font-weight:600;color:{SUB_INK};padding:2px 10px;border-radius:999px;background:rgba(255,255,255,.07);border:1px solid rgba(255,255,255,.12)}}
.rt{{font-family:Inter,sans-serif;font-weight:700;line-height:1.18;letter-spacing:-.015em;color:{INK};overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
.trow{{display:flex;gap:8px;flex-wrap:wrap;margin-top:1px}}
.mini-tag{{font-size:16px;font-weight:600;padding:3px 11px;border-radius:999px;border:1px solid;letter-spacing:.01em}}
.cn-chip{{font-size:15px;font-weight:700;padding:3px 11px;border-radius:999px;color:{GOLD};border:1px solid {hex_rgba(GOLD,0.42)};background:{hex_rgba(GOLD,0.12)};letter-spacing:.02em}}
.empty{{text-align:center;font-family:'Roboto Slab',serif;font-size:38px;line-height:1.38;color:{INK}}}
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
    tsize = 58 if len(title) <= 56 else (50 if len(title) <= 88 else 44)
    _, full_badge, tier_color = _tier_meta(it)
    project = clean(it.get("project_name")) or clean(it.get("repo")) or "Project"
    repo = clean(it.get("repo"))
    number = int(it.get("number") or 0)
    lang = clean(it.get("repo_language"))
    proj_desc = short_abstract(it.get("project_description") or "", 170)
    summary = short_abstract(it.get("summary") or proj_desc, 260)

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
        meta_pills.append(f'<span class="pill pill-open">Unclaimed</span>')
    if comments > 0:
        meta_pills.append(f'<span class="pill pill-neutral">{BUBBLE}{plural(comments, "comment")}</span>')

    if it.get("is_collab_network"):
        meta_pills.insert(
            0,
            f'<span class="pill pill-cn">Collab Network Partner</span>',
        )

    dots = "".join(f'<i class="{"on" if i == rank else ""}"></i>' for i in range(1, total + 1))
    foot_meta = f"ONM Ecosystem Pulse · {repo}#{number}"

    css = f""".main{{flex:1;display:flex;flex-direction:column;justify-content:flex-start;padding:112px 8px 0}}
.head{{display:flex;align-items:center;justify-content:space-between;gap:16px;min-height:122px}}
.rank{{font-family:'Roboto Slab',serif;font-weight:700;font-size:130px;line-height:1;letter-spacing:-.02em;background:linear-gradient(135deg,{CORAL} 0%,{GOLD} 55%,{SAGE} 100%);-webkit-background-clip:text;color:transparent}}
.rank small{{font-size:42px;font-weight:500;margin-left:6px;color:{MUTED_META};-webkit-text-fill-color:{MUTED_META}}}
.chips{{display:flex;gap:10px;flex-wrap:wrap;justify-content:flex-end}}
.chip{{display:inline-flex;align-items:center;gap:8px;font-size:23px;font-weight:700;letter-spacing:.03em;border:2px solid;border-radius:999px;padding:8px 19px;background:rgba(16,15,24,0.72);box-shadow:0 4px 16px rgba(0,0,0,0.28)}}
.chip .ico{{width:21px;height:21px;flex:none}}
.chip-lang{{color:{SUB_INK};border-color:rgba(255,255,255,.26);background:rgba(16,15,24,0.68)}}
.proj-banner{{display:inline-flex;align-items:center;gap:12px;margin:22px 0 18px;padding:11px 22px;border-radius:14px;background:rgba(223,120,71,.11);border:1px solid rgba(224,183,88,.28);max-width:100%;align-self:flex-start}}
.proj-banner .ico{{width:26px;height:26px;color:{GOLD};flex:none}}
.pb-name{{font-size:28px;font-weight:700;color:{INK};white-space:nowrap}}
.pb-repo{{font-size:23px;font-weight:500;color:{GOLD};white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.title{{font-family:'Roboto Slab',serif;font-weight:700;font-size:{tsize}px;line-height:1.16;letter-spacing:-.015em;color:{INK};margin:0 0 14px;overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}}
.pdesc{{font-size:28px;font-weight:500;line-height:1.30;color:{MUTED_META};margin-bottom:22px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
.summary{{position:relative;font-size:32px;font-weight:400;line-height:1.44;color:{BODY_SLATE};padding:20px 24px 20px 28px;border-radius:16px;background:rgba(255,255,255,.034);border:1px solid rgba(255,255,255,.08);display:-webkit-box;-webkit-line-clamp:5;-webkit-box-orient:vertical;overflow:hidden}}
.summary::before{{content:"";position:absolute;left:0;top:16px;bottom:16px;width:4px;border-radius:2px;background:linear-gradient(180deg,{CORAL} 0%,{GOLD} 55%,{TEAL} 100%)}}
.pills{{display:flex;gap:12px;margin-top:26px;flex-wrap:wrap}}
.pill{{display:inline-flex;align-items:center;gap:8px;font-size:24px;font-weight:600;padding:8px 18px;border-radius:999px;border:1px solid}}
.pill .ico{{width:21px;height:21px;flex:none}}
.pill-neutral{{color:{SUB_INK};border-color:rgba(255,255,255,.16);background:rgba(255,255,255,.05)}}
.pill-open{{color:{SAGE};border-color:{hex_rgba(SAGE,0.40)};background:{hex_rgba(SAGE,0.12)}}}
.pill-cn{{color:{GOLD};border-color:{hex_rgba(GOLD,0.42)};background:{hex_rgba(GOLD,0.12)};font-weight:700}}
.dots{{display:flex;gap:14px;justify-content:center;margin-top:14px}}
.dots i{{width:14px;height:14px;border-radius:50%;background:rgba(255,255,255,.18)}}.dots i.on{{background:{CORAL};width:40px;border-radius:7px}}
.foot-meta{{margin-top:10px;text-align:center;font-size:23px;font-weight:500;color:{MUTED_META}}}"""

    pdesc_html = f'<div class="pdesc">{html.escape(proj_desc)}</div>' if proj_desc and proj_desc != summary else ""
    summary_html = f'<div class="summary">{html.escape(summary)}</div>' if summary else ""

    return slide_page(
        f"""<div class="main">
<div class="head"><div class="rank">#{rank}<small>/ {total}</small></div><div class="chips">{''.join(chips)}</div></div>
<div class="proj-banner">{CODE_REPO}<span class="pb-name">{html.escape(project)}</span><span class="pb-repo">{html.escape(repo)}#{number}</span></div>
<div class="title">{html.escape(title)}</div>
{pdesc_html}
{summary_html}
<div class="pills">{''.join(meta_pills)}</div>
</div><div class="dots">{dots}</div><div class="foot-meta">{html.escape(foot_meta)}</div>""",
        t,
        css,
    )


def cta_slide(data: dict, t: dict, discord_url: str, cta_pill_text: str = "Mission Board & project links in post") -> str:
    short = discord_url.replace("https://", "")
    logo = asset_uri("ONM-logo.png")

    css = f"""
.main{{flex:1;display:flex;flex-direction:column;justify-content:center;align-items:center;text-align:center;padding:0 6px}}
.olog{{width:146px;height:146px;filter:brightness(1.16) drop-shadow(0 8px 26px rgba(223,120,71,.30))}}
.oname{{font-size:44px;font-weight:700;letter-spacing:-.015em;color:{INK};margin:14px 0 36px}}
.big{{font-family:'Roboto Slab',serif;font-weight:700;font-size:70px;line-height:1.09;letter-spacing:-.02em;color:{INK};max-width:960px;margin-bottom:46px}}
.big em{{font-style:normal;background:linear-gradient(120deg,{CORAL} 0%,{GOLD} 100%);-webkit-background-clip:text;color:transparent}}
.steps{{width:100%;max-width:976px;display:flex;flex-direction:column;gap:24px;margin-bottom:50px;text-align:left}}
.step{{display:flex;align-items:center;gap:26px;padding:28px 34px;border-radius:24px;background:rgba(255,255,255,.046);border:1.5px solid rgba(255,255,255,.10);box-shadow:0 14px 32px rgba(0,0,0,.24)}}
.s-ico{{flex:0 0 88px;width:88px;height:88px;border-radius:50%;display:flex;align-items:center;justify-content:center}}
.s-ico.open{{background:rgba(223,120,71,.18);border:1.5px solid rgba(223,120,71,.42);color:{CORAL}}}
.s-ico.code{{background:rgba(224,183,88,.16);border:1.5px solid rgba(224,183,88,.40);color:{GOLD}}}
.s-ico .ico{{width:44px;height:44px}}
.s-title{{font-family:Inter,sans-serif;font-weight:700;font-size:35px;line-height:1.18;letter-spacing:-.015em;color:{INK}}}
.s-desc{{font-size:28px;font-weight:500;line-height:1.36;color:{SUB_INK};margin-top:8px}}
.link{{width:100%;max-width:920px;font-size:37px;font-weight:700;letter-spacing:-.01em;color:#ffffff;padding:26px 40px;border-radius:999px;background:linear-gradient(120deg,#7a341b 0%,#532d48 52%,#1c5658 100%);border:2px solid rgba(224,183,88,.55);text-shadow:0 2px 6px rgba(0,0,0,.35);box-shadow:0 16px 38px rgba(0,0,0,.40)}}
.foot{{margin-top:30px;font-size:30px;font-weight:600;letter-spacing:-.005em;color:{GOLD}}}"""

    inner = f"""<div class="main">
<img class="olog" src="{logo}"><div class="oname">Open Neuromorphic</div>
<div class="big">Signal-boosting open<br><em>neuromorphic</em> tooling</div>
<div class="steps">
  <div class="step"><div class="s-ico open">{ISSUE_OPEN}</div><div><div class="s-title">Explore the Mission Board</div><div class="s-desc">Follow active partner projects &amp; look for <strong>good first issue</strong> / <strong>help wanted</strong> tasks.</div></div></div>
  <div class="step"><div class="s-ico code">{CODE_REPO}</div><div><div class="s-title">Highlight Your Project</div><div class="s-desc">Join the <strong>ONM Collaboration Network</strong> on Discord &amp; tag starter issues to get featured.</div></div></div>
</div>
<div class="link">{html.escape(cta_pill_text)}</div>
<div class="foot">open-neuromorphic.org · {html.escape(short)}</div></div>"""
    return slide_page(inner, t, css)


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
