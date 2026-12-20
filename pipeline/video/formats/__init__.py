from __future__ import annotations

from pipeline.video.formats import linkedin, youtube

FORMATS = {
    "linkedin": linkedin,
    "youtube": youtube,
}


def get_format(name: str):
    if name not in FORMATS:
        available = ", ".join(sorted(FORMATS))
        raise ValueError(f"Unknown video format '{name}'. Available: {available}")
    return FORMATS[name]
