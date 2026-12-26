from __future__ import annotations

from pipeline.video.formats import bluesky, linkedin, youtube
from pipeline.video.formats.mission_board import MISSION_BOARD_FORMATS

FORMATS = {
    "bluesky": bluesky,
    "linkedin": linkedin,
    "youtube": youtube,
}

SERIES_FORMATS = {
    "research": FORMATS,
    "mission_board": MISSION_BOARD_FORMATS,
}


def get_format(name: str, series: str = "research"):
    registry = SERIES_FORMATS.get(series)
    if registry is None:
        available_series = ", ".join(sorted(SERIES_FORMATS))
        raise ValueError(f"Unknown video series '{series}'. Available: {available_series}")
    if name not in registry:
        available = ", ".join(sorted(registry))
        raise ValueError(f"Unknown video format '{name}'. Available: {available}")
    return registry[name]
