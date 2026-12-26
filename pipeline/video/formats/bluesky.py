"""Bluesky 4:5 (1080x1350) dark-mode Neuromorphic Landscape slide templates (~50s)."""
from __future__ import annotations

from pipeline.video.formats import linkedin
from pipeline.video.slides_common import TOP_N, rank_items

NAME = "bluesky"
WIDTH = linkedin.WIDTH
HEIGHT = linkedin.HEIGHT

# Total stitched duration with XFADE_S = 0.50 across 7 slides:
# 6.5 + 5*8.0 + 6.5 - 6*0.50 = 50.0s
DUR = {"intro": 6.5, "entry": 8.0, "cta": 6.5}


def slide_duration_for(stem: str) -> float:
    if stem.startswith("00_"):
        return DUR["intro"]
    if stem.startswith("99_"):
        return DUR["cta"]
    return DUR["entry"]


def cta_slide(data: dict, t: dict, discord_url: str) -> str:
    return linkedin.cta_slide(data, t, discord_url=discord_url).replace(
        "Join on Discord · Link in post",
        "Join on Discord · Link in thread",
    )


def build_slides(
    data: dict,
    theme: dict,
    discord_url: str,
    force_rerank: bool = False,
    include_cta: bool = True,
) -> list[tuple[str, str, float]]:
    items = rank_items(list(data.get("items") or []), limit=data.get("limit") or TOP_N, force_rerank=force_rerank)
    specs: list[tuple[str, str, float]] = [
        ("00_intro", linkedin.intro_slide(data, items, theme), DUR["intro"]),
        *[(f"{it['rank']:02d}_paper", linkedin.entry_slide(it, len(items), data, theme), DUR["entry"]) for it in items],
    ]
    if include_cta:
        specs.append(("99_cta", cta_slide(data, theme, discord_url=discord_url), DUR["cta"]))
    return specs
