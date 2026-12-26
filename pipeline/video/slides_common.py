from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from services.arxiv import is_permissive_open_license

PACKAGE_DIR = Path(__file__).resolve().parent
ASSETS = PACKAGE_DIR / "assets"
TOP_N = 5

REQUIRED_FONT_FILES = (
    ("Inter", 400, "inter-v19-latin-regular.woff2"),
    ("Inter", 500, "inter-v19-latin-500.woff2"),
    ("Inter", 600, "inter-v19-latin-600.woff2"),
    ("Inter", 700, "inter-v19-latin-700.woff2"),
    ("Roboto Slab", 500, "roboto-slab-v35-latin-500.woff2"),
    ("Roboto Slab", 700, "roboto-slab-v35-latin-700.woff2"),
)

_LATEX_SYMBOLS = {
    "times": "×", "mu": "μ", "alpha": "α", "beta": "β", "gamma": "γ",
    "delta": "δ", "epsilon": "ε", "theta": "θ", "sigma": "σ", "omega": "ω",
    "sim": "~", "approx": "≈", "leq": "≤", "le": "≤", "geq": "≥", "ge": "≥",
    "pm": "±", "neq": "≠", "rightarrow": "→", "to": "→",
}
_LATEX_RE = re.compile(r"\\(" + "|".join(_LATEX_SYMBOLS) + r")(?![A-Za-z])")
_SUB_MAP = str.maketrans("0123456789+-=()aeoxhklmnpst", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₒₓₕₖₗₘₙₚₛₜ")
_SUP_MAP = str.maketrans("0123456789+-=()ni", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ")

FLAME = (
    '<svg viewBox="0 0 24 24" class="ico">'
    '<path fill="url(#gf)" d="M12.5 2C15.6 5.2 19.5 8.6 19.5 14.2 19.5 18.6 16.2 22 12 22'
    ' 7.8 22 4.5 18.6 4.5 14.2 4.5 11.6 5.4 9.7 6.6 8.2 6.8 10.1 7.7 11.1 8.8 11.5'
    ' 9.1 7.6 10.8 4.4 12.5 2z"/>'
    '<path fill="url(#gf-core)" d="M12.3 11.8C14.1 13.7 15.6 15.3 15.6 17.4'
    ' 15.6 19.4 14 20.8 12 20.8 10 20.8 8.4 19.4 8.4 17.4'
    ' 8.4 15.6 9.7 14.2 11 12.9 11.5 12.4 12 12 12.3 11.8z"/>'
    '</svg>'
)
BUBBLE = (
    '<svg viewBox="0 0 24 24" class="ico"><path fill="none" stroke="currentColor" stroke-width="2.2" '
    'stroke-linejoin="round" d="M4 5h16v11H9l-5 4z"/></svg>'
)
PEOPLE = (
    '<svg viewBox="0 0 24 24" class="ico"><path fill="none" stroke="currentColor" stroke-width="2.1" '
    'stroke-linecap="round" d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2m7-10a4 4 0 1 0 0-8 4 4 0 0 0 0 8z'
    'm13 10v-2a4 4 0 0 0-3-3.87m-4-12a4 4 0 0 1 0 7.75"/></svg>'
)
ISSUE_OPEN = (
    '<svg viewBox="0 0 24 24" class="ico"><circle cx="12" cy="12" r="9" fill="none" '
    'stroke="currentColor" stroke-width="2.2"/><circle cx="12" cy="12" r="2.6" fill="currentColor"/></svg>'
)
CODE_REPO = (
    '<svg viewBox="0 0 24 24" class="ico"><path fill="none" stroke="currentColor" stroke-width="2.2" '
    'stroke-linecap="round" stroke-linejoin="round" d="M8.5 7L3 12l5.5 5M15.5 7L21 12l-5.5 5M13.5 5l-3 14"/></svg>'
)
TAG_SPARK = (
    '<svg viewBox="0 0 24 24" class="ico"><path fill="none" stroke="currentColor" stroke-width="2.1" '
    'stroke-linejoin="round" d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/>'
    '<circle cx="7" cy="7" r="1.5" fill="currentColor"/></svg>'
)


def asset_path(*parts: str) -> Path:
    path = ASSETS
    for part in parts:
        path = path / part
    return path


def asset_uri(*parts: str) -> str:
    return asset_path(*parts).resolve().as_uri()


def missing_assets() -> list[str]:
    missing: list[str] = []
    for rel in (asset_path("theme.json"), asset_path("ONM-logo.png")):
        if not rel.is_file():
            missing.append(str(rel))
    for _, _, font_file in REQUIRED_FONT_FILES:
        fp = asset_path("fonts", font_file)
        if not fp.is_file():
            missing.append(str(fp))
    return missing


def load_theme() -> dict:
    t = json.loads(asset_path("theme.json").read_text(encoding="utf-8"))
    c = t["colors"]["default"]
    return {
        "primary": c["theme_color"]["primary"],
        "secondary": c["theme_color"]["secondary"],
        "accent": c["theme_color"]["accent"],
        "text": c["text_color"]["default"],
        "text_dark": c["text_color"]["dark"],
        "text_light": c["text_color"]["light"],
        "border": c["theme_color"]["border"],
    }


def _parse_hex(color: str) -> tuple[int, int, int] | None:
    h = color.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    if len(h) == 6:
        try:
            return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        except ValueError:
            return None
    return None


def hex_rgba(color: str, alpha: float) -> str:
    rgb = _parse_hex(color)
    if rgb is None:
        return color
    return f"rgba({rgb[0]},{rgb[1]},{rgb[2]},{alpha:.3f})"


def mix_hex(c1: str, c2: str, w1: float = 0.5) -> str:
    rgb1, rgb2 = _parse_hex(c1), _parse_hex(c2)
    if rgb1 is None or rgb2 is None:
        return c2
    w2 = 1.0 - w1
    r = round(rgb1[0] * w1 + rgb2[0] * w2)
    g = round(rgb1[1] * w1 + rgb2[1] * w2)
    b = round(rgb1[2] * w1 + rgb2[2] * w2)
    return f"#{r:02x}{g:02x}{b:02x}"


def fonts_css() -> str:
    rules = []
    for fam, w, f in REQUIRED_FONT_FILES:
        fp = asset_path("fonts", f)
        if fp.is_file():
            rules.append(
                f"@font-face{{font-family:'{fam}';font-weight:{w};src:url('{fp.resolve().as_uri()}') format('woff2');}}"
            )
    return "".join(rules)


def plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def clean(text: str | None) -> str:
    """Convert common LaTeX math symbols/subscripts and strip stray markup."""
    if not text:
        return ""
    text = text.replace(r"\$", "\x00ESCAPED_DOLLAR\x00").replace(r"\_", "_")
    text = _LATEX_RE.sub(lambda m: _LATEX_SYMBOLS[m.group(1)], text)
    text = re.sub(r"_\{([^}]+)\}", lambda m: m.group(1).translate(_SUB_MAP), text)
    text = re.sub(r"\^\{([^}]+)\}", lambda m: m.group(1).translate(_SUP_MAP), text)
    text = re.sub(r"_([0-9])", lambda m: m.group(1).translate(_SUB_MAP), text)
    text = re.sub(r"\^([0-9a-zA-Z])", lambda m: m.group(1).translate(_SUP_MAP), text)
    text = re.sub(r"\\[A-Za-z]+", "", text)
    text = text.replace("{", "").replace("}", "").replace("$", "")
    text = text.replace("``", '"').replace("''", '"').replace("\x00ESCAPED_DOLLAR\x00", "$")
    return re.sub(r"\s+", " ", text).strip()


def filter_permissive_items(items: list[dict]) -> list[dict]:
    """Keeps only permissive open-access papers (CC BY, CC BY-SA, CC0, etc.), excluding NC/ND/Silver."""
    kept: list[dict] = []
    for it in items:
        if str(it.get("onr_tier") or "").strip().lower() == "silver":
            continue
        if not is_permissive_open_license(it.get("license"), it.get("license_display")):
            continue
        kept.append(it)
    return kept


def rank_items(
    items: list[dict],
    limit: int | None = None,
    force_rerank: bool = False,
    permissive_only: bool = True,
) -> list[dict]:
    cap = int(limit or TOP_N)
    copied = [dict(it) for it in items]
    if permissive_only:
        copied = filter_permissive_items(copied)

    has_upstream_ranks = (
        copied
        and not force_rerank
        and all(isinstance(it.get("rank"), int) and it["rank"] > 0 for it in copied)
        and len({it["rank"] for it in copied}) == len(copied)
    )
    if has_upstream_ranks:
        ranked = sorted(copied, key=lambda it: it["rank"])[:cap]
    else:
        def key(it: dict):
            pub = it.get("published_date") or "9999"
            return (-(it.get("flame_count") or 0), -(it.get("thread_messages") or 0), pub)

        ranked = sorted(copied, key=key)[:cap]

    for i, it in enumerate(ranked, 1):
        it["rank"] = i
    return ranked


def authors_line(it: dict, max_names: int = 4) -> str:
    authors = [clean(a) for a in (it.get("authors") or []) if a]
    if authors:
        if len(authors) <= max_names:
            return ", ".join(authors)
        return ", ".join(authors[:max_names]) + f" + {len(authors) - max_names} more"
    if it.get("authors_display"):
        return clean(it["authors_display"])
    return ""


def fit_authors(it: dict, max_chars: int, max_names: int = 10) -> str:
    names = [clean(a) for a in (it.get("authors") or []) if a]
    if not names:
        return authors_line(it, max_names=min(max_names, 4))
    if len(names) <= max_names:
        full = ", ".join(names)
        if len(full) <= max_chars:
            return full
    upper = min(len(names) - 1, max_names)
    for k in range(upper, 0, -1):
        cand = ", ".join(names[:k]) + f" + {len(names) - k} more"
        if len(cand) <= max_chars or k == 1:
            return cand
    return names[0]


def fmt_window(data: dict) -> str:
    w = data.get("window") or {}
    try:
        s = datetime.fromisoformat(w["start_utc"].replace("Z", "+00:00"))
        e = datetime.fromisoformat(w["end_utc"].replace("Z", "+00:00"))
        if s.year == e.year and s.month == e.month:
            return f"{s:%b} {s.day} – {e.day}, {e:%Y}"
        if s.year == e.year:
            return f"{s:%b} {s.day} – {e:%b} {e.day}, {e:%Y}"
        return f"{s:%b} {s.day}, {s:%Y} – {e:%b} {e.day}, {e:%Y}"
    except (KeyError, ValueError, TypeError, AttributeError):
        return ""


def fmt_duration(hours: int | None) -> str:
    h = int(hours or 168)
    if h >= 24 and h % 24 == 0:
        return f"{h // 24}-day"
    return f"{h}-hour"


def _clean_channel_name(raw: str | None, fallback: str) -> str:
    name = (raw or fallback).strip().lstrip("#")
    cleaned = re.sub(r"^[^\w-]+", "", name).strip()
    return cleaned or name or fallback


def channel_copy(data: dict) -> tuple[str, str, str]:
    feed = _clean_channel_name(data.get("channel_name"), "research-feed")
    disc = _clean_channel_name(data.get("discussion_channel_name"), "research")
    return feed, disc, fmt_duration(data.get("discussion_duration_hours"))


def short_abstract(text: str, limit: int = 210) -> str:
    text = clean(text)
    if len(text) <= limit:
        return text
    cut = text[:limit]
    dot = cut.rfind(". ")
    min_sentence_cut = max(120, int(limit * 0.55))
    return cut[:dot + 1] if dot > min_sentence_cut else cut.rsplit(" ", 1)[0] + "…"


def fmt_relative_age(iso_str: str | None, reference_iso: str | None = None) -> str:
    """Formats an ISO timestamp as a compact human-readable age label."""
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if reference_iso:
            ref = datetime.fromisoformat(str(reference_iso).replace("Z", "+00:00"))
            if ref.tzinfo is None:
                ref = ref.replace(tzinfo=timezone.utc)
        else:
            ref = datetime.now(timezone.utc)
        days = int(max(0.0, (ref - dt).total_seconds()) // 86400)
        if days == 0:
            return "Today"
        if days == 1:
            return "1d ago"
        if days < 14:
            return f"{days}d ago"
        if days < 60:
            return f"{days // 7}w ago"
        return f"{dt:%b %Y}"
    except (ValueError, TypeError):
        return ""
