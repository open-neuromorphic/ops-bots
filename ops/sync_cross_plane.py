#!/usr/bin/env python3
"""
Strictly read-only cross-plane state compiler for ONM.

Collects compact, non-sensitive operational ground truth from:
1. Live Discord taxonomy & onboarding (via ops/discord_inspect.py, read-only)
2. Local open-neuromorphic.github.io content directories (Hardware, Software, Ecosystem Directory)
3. Canonical ONM open-license policy & Scribe monitored channels

Writes atomically to ~/Documents/onm-library/meta/cross_plane_state.json so both
Antigravity and AI Studio EC XML bundles (context_engine/builder.py) share the exact same snapshot.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from models.meta import atomic_write_text

DEFAULT_WEBSITE_DIR = Path("/home/iguana/Projects/WebstormProjects/open-neuromorphic.github.io")


def _extract_yaml_frontmatter(text: str) -> str:
    if not text.startswith("---"):
        return ""
    end = text.find("\n---", 3)
    if end == -1:
        return ""
    return text[3:end]


def _extract_scalar(frontmatter: str, key: str) -> str | None:
    m = re.search(rf"^\s*{re.escape(key)}\s*:\s*['\"]?([^'\"\n#]+?)['\"]?\s*$", frontmatter, re.MULTILINE)
    return m.group(1).strip() if m else None


def _count_leaf_bundles(section_dir: Path, recursive: bool = False) -> list[str]:
    if not section_dir.is_dir():
        return []
    slugs: list[str] = []
    if recursive:
        for index_file in sorted(section_dir.rglob("index.md")):
            rel_parts = index_file.relative_to(section_dir).parts
            if any(p.startswith("_") or p.startswith(".") for p in rel_parts):
                continue
            slugs.append("/".join(rel_parts[:-1]))
        return slugs
    for child in sorted(section_dir.iterdir()):
        if child.name.startswith("_") or child.name.startswith("."):
            continue
        if child.is_dir() and (child / "index.md").is_file():
            slugs.append(child.name)
        elif child.is_file() and child.suffix == ".md":
            slugs.append(child.stem)
    return slugs


def summarize_website_directories(website_dir: Path) -> dict[str, Any]:
    if not website_dir.is_dir():
        return {"available": False, "path": str(website_dir)}

    hw_slugs = _count_leaf_bundles(website_dir / "content" / "neuromorphic-computing" / "hardware", recursive=True)
    sw_slugs = _count_leaf_bundles(website_dir / "content" / "neuromorphic-computing" / "software", recursive=True)
    sw_by_category: dict[str, int] = {}
    for s in sw_slugs:
        cat = s.split("/", 1)[0] if "/" in s else "uncategorized"
        sw_by_category[cat] = sw_by_category.get(cat, 0) + 1

    eco_dir = website_dir / "content" / "ecosystem" / "directory"
    partners_active: list[dict[str, str]] = []
    partners_preview: list[dict[str, str]] = []
    listed_orgs: list[str] = []

    if eco_dir.is_dir():
        for slug in _count_leaf_bundles(eco_dir):
            index_file = eco_dir / slug / "index.md"
            if not index_file.is_file():
                continue
            fm = _extract_yaml_frontmatter(index_file.read_text(encoding="utf-8", errors="ignore"))
            title = _extract_scalar(fm, "title") or slug
            has_collab = bool(re.search(r"^\s*collaboration_network\s*:", fm, re.MULTILINE))
            enabled = bool(re.search(r"^\s*enabled\s*:\s*true\b", fm, re.MULTILINE | re.IGNORECASE))
            status = (_extract_scalar(fm, "status") or "").lower()
            if has_collab and enabled:
                entry = {"slug": slug, "title": title}
                if status == "active":
                    partners_active.append(entry)
                else:
                    partners_preview.append(entry)
            else:
                listed_orgs.append(slug)

    return {
        "available": True,
        "source_path": str(website_dir),
        "hardware_guides_count": len(hw_slugs),
        "software_guides_count": len(sw_slugs),
        "software_guides_by_category": sw_by_category,
        "ecosystem_directory": {
            "active_partners_count": len(partners_active),
            "preview_partners_count": len(partners_preview),
            "listed_orgs_count": len(listed_orgs),
            "active_partners": partners_active,
            "preview_partners": partners_preview,
        },
        "canonical_routes": {
            "open_definition": "/about/governance/open-definition/",
            "ecosystem_directory": "/ecosystem/directory/",
            "collaboration_network": "/supporters/collaboration-network/",
            "supporters": "/supporters/",
        },
    }


def summarize_discord_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    guild = snap.get("guild", {})
    humans = guild.get("human_members_counted") or 0
    tagged = guild.get("humans_with_any_role") or 0
    tagged_pct = round((tagged / humans) * 100, 1) if humans else None

    onboarding_prompts = []
    for p in (snap.get("onboarding") or {}).get("prompts", []):
        opts = []
        for o in p.get("options", []):
            opts.append({
                "title": o.get("title"),
                "role_names": o.get("role_names", []),
                "member_count": o.get("member_count"),
            })
        onboarding_prompts.append({
            "title": p.get("title"),
            "required": bool(p.get("required")),
            "options": opts,
        })

    channels_by_category: dict[str, list[dict[str, Any]]] = {}
    for ch in snap.get("channels", []):
        if ch.get("type") == "category":
            continue
        cat = ch.get("category") or "Uncategorized"
        channels_by_category.setdefault(cat, []).append({
            "name": ch.get("name"),
            "type": ch.get("type"),
            "days_since_activity": ch.get("days_since_activity"),
            "active_threads": ch.get("active_threads_count", 0),
        })

    monitored = {
        ch.key: {
            "channel_id": ch.channel_id,
            "channel_name": ch.channel_name,
            "audience_tier": ch.audience_tier,
        }
        for ch in getattr(config, "DISCORD_CHANNELS", [])
    }

    return {
        "captured_at": snap.get("captured_at"),
        "guild_name": guild.get("name"),
        "human_members": humans,
        "bot_members": guild.get("bot_members_counted"),
        "humans_with_any_role": tagged,
        "self_tagged_pct": tagged_pct,
        "onboarding_prompts": onboarding_prompts,
        "scribe_monitored_channels": monitored,
        "visible_channels_by_category": channels_by_category,
    }


def build_cross_plane_state(
    website_dir: Path,
    skip_discord: bool = False,
    discord_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    discord_section: dict[str, Any]
    if discord_snapshot is not None:
        discord_section = summarize_discord_snapshot(discord_snapshot)
    elif skip_discord:
        discord_section = {"skipped": True}
    else:
        from ops.discord_inspect import collect_snapshot
        snap = collect_snapshot(include_members=True)
        discord_section = summarize_discord_snapshot(snap)

    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "open_policy": {
            "canonical_doc": "communications/docs/policies/open-definition.md",
            "allowed_permissive_licenses": ["CC BY", "CC BY-SA", "CC0 / Public Domain", "MIT", "Apache 2.0", "BSD"],
            "excluded_from_open_feeds": ["CC BY-NC", "CC BY-ND", "CC BY-NC-SA", "CC BY-NC-ND", "arXiv non-exclusive"],
        },
        "discord": discord_section,
        "website": summarize_website_directories(website_dir),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compile compact cross-plane ONM state into onm-library/meta/cross_plane_state.json."
    )
    parser.add_argument(
        "--website-dir",
        type=Path,
        default=DEFAULT_WEBSITE_DIR,
        help="Path to local open-neuromorphic.github.io checkout or worktree.",
    )
    parser.add_argument(
        "--skip-discord",
        action="store_true",
        help="Skip live read-only Discord API snapshot.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(config.META_DIR) / "cross_plane_state.json",
        help="Output JSON path (default: onm-library/meta/cross_plane_state.json).",
    )
    args = parser.parse_args()

    state = build_cross_plane_state(website_dir=args.website_dir, skip_discord=args.skip_discord)
    out_path = args.out.resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_path, json.dumps(state, indent=2) + "\n")
    size_kb = out_path.stat().st_size / 1024
    print(f"Wrote {out_path} ({size_kb:.1f} KB)")


if __name__ == "__main__":
    main()
