#!/usr/bin/env python3
"""
Strictly read-only cross-plane state compiler for ONM.

Collects compact, non-sensitive operational ground truth from:
1. Live Discord taxonomy & onboarding (via ops/discord_inspect.py, read-only)
2. Local open-neuromorphic.github.io compiled SSOTs (data/site_graph.json,
   data/organizations.toml, data/governance.toml, data/schema.toml) & content directories
3. Local open-neuromorphic/communications ratified policies & governance docs

Writes atomically to ~/Documents/onm-library/meta/cross_plane_state.json so both
Antigravity and AI Studio EC XML bundles (context_engine/builder.py) share the exact same snapshot.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from models.meta import atomic_write_text

DEFAULT_WEBSITE_DIR = Path("/home/iguana/Projects/WebstormProjects/open-neuromorphic.github.io")
DEFAULT_COMMUNICATIONS_DIR = Path("/home/iguana/Projects/WebstormProjects/communications")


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


def _load_toml(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _summarize_site_graph(website_dir: Path) -> dict[str, Any] | None:
    sg_path = website_dir / "data" / "site_graph.json"
    if not sg_path.is_file():
        return None
    try:
        sg = json.loads(sg_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    meta = sg.get("meta") or {}
    initiatives = sg.get("initiatives") or {}
    initiatives_by_state: dict[str, list[str]] = {}
    for slug, entry in sorted(initiatives.items()):
        if isinstance(entry, dict):
            state = str(entry.get("state") or "unknown")
            initiatives_by_state.setdefault(state, []).append(slug)

    contributors = sg.get("contributors") or {}
    by_slug = contributors.get("by_slug") or {}
    voting_members = contributors.get("voting_members") or []
    stewardship = sg.get("stewardship") or {}

    return {
        "schema_version": meta.get("schema_version"),
        "counts": meta.get("counts") or {},
        "initiatives_by_state": initiatives_by_state,
        "stewardship_sections": sorted(stewardship.keys()),
        "contributors_summary": {
            "total_profiles": len(by_slug),
            "directory_counts": contributors.get("directory_counts") or {},
            "voting_members_count": len(voting_members),
        },
    }


def _summarize_organizations(website_dir: Path) -> dict[str, Any] | None:
    raw = _load_toml(website_dir / "data" / "organizations.toml")
    if not raw:
        return None
    orgs = raw.get("organizations") or []
    by_kind: dict[str, int] = {}
    entries: list[dict[str, Any]] = []
    for o in orgs:
        if not isinstance(o, dict) or not o.get("slug"):
            continue
        kind = str(o.get("kind") or "unknown")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        entries.append({
            "slug": o["slug"],
            "name": o.get("name") or o["slug"],
            "kind": kind,
            "has_website": bool(o.get("website")),
        })
    entries.sort(key=lambda e: e["slug"])
    return {
        "count": len(entries),
        "by_kind": dict(sorted(by_kind.items())),
        "entries": entries,
    }


def _summarize_governance(website_dir: Path) -> dict[str, Any] | None:
    raw = _load_toml(website_dir / "data" / "governance.toml")
    if not raw:
        return None
    clt = [
        {"slug": e.get("slug"), "role": e.get("role"), "since": e.get("since")}
        for e in (raw.get("core_leadership_team") or [])
        if isinstance(e, dict)
    ]
    voting = [
        e.get("slug") or e.get("name")
        for e in (raw.get("voting_members") or [])
        if isinstance(e, dict) and (e.get("slug") or e.get("name"))
    ]
    founders = [
        e.get("slug")
        for e in (raw.get("founders") or [])
        if isinstance(e, dict) and e.get("slug")
    ]
    return {
        "core_leadership_team": clt,
        "voting_members_count": len(voting),
        "voting_members": voting,
        "founders": founders,
    }


def _summarize_schema(website_dir: Path) -> dict[str, Any] | None:
    raw = _load_toml(website_dir / "data" / "schema.toml")
    if not raw:
        return None
    enums = raw.get("enums") or {}
    deprecated = [
        d.get("key")
        for d in (raw.get("deprecated_keys") or [])
        if isinstance(d, dict) and d.get("key")
    ]
    return {
        "initiative_statuses": enums.get("initiative_statuses") or [],
        "organization_kinds": enums.get("organization_kinds") or [],
        "governance_sources": enums.get("governance_sources") or [],
        "deprecated_keys": deprecated,
    }


def summarize_website_directories(website_dir: Path) -> dict[str, Any]:
    if not website_dir.is_dir():
        return {"available": False, "path": str(website_dir)}

    hw_slugs = _count_leaf_bundles(website_dir / "content" / "neuromorphic-computing" / "hardware", recursive=True)
    sw_slugs = _count_leaf_bundles(website_dir / "content" / "neuromorphic-computing" / "software", recursive=True)
    sw_by_category: dict[str, int] = {}
    for s in sw_slugs:
        cat = s.split("/", 1)[0] if "/" in s else "uncategorized"
        sw_by_category[cat] = sw_by_category.get(cat, 0) + 1

    eco_dir_new = website_dir / "content" / "neuromorphic-computing" / "organizations"
    eco_dir_legacy = website_dir / "content" / "ecosystem" / "directory"
    eco_dir = eco_dir_new if eco_dir_new.is_dir() else eco_dir_legacy
    eco_route = "/neuromorphic-computing/organizations/" if eco_dir_new.is_dir() else "/ecosystem/directory/"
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

    result: dict[str, Any] = {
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
            "ecosystem_directory": eco_route,
            "collaboration_network": "/supporters/collaboration-network/",
            "supporters": "/supporters/",
            "knowledge_graph": "/graph.json",
            "llms_txt": "/llms.txt",
            "search_index": "/searchindex.json",
        },
    }

    site_graph = _summarize_site_graph(website_dir)
    if site_graph is not None:
        result["site_graph"] = site_graph
    orgs = _summarize_organizations(website_dir)
    if orgs is not None:
        result["organizations"] = orgs
    gov = _summarize_governance(website_dir)
    if gov is not None:
        result["governance"] = gov
    schema = _summarize_schema(website_dir)
    if schema is not None:
        result["schema"] = schema

    return result


def summarize_communications_repo(communications_dir: Path) -> dict[str, Any]:
    if not communications_dir.is_dir():
        return {"available": False, "path": str(communications_dir)}
    docs_dir = communications_dir / "docs"
    use_docs_root = (
        (docs_dir / "ONM-Organisational-Charter.md").is_file()
        or (docs_dir / "policies").is_dir()
    )
    base_dir = docs_dir if use_docs_root else communications_dir
    layout = "docs" if use_docs_root else "root"

    charter = base_dir / "ONM-Organisational-Charter.md"
    policies_dir = base_dir / "policies"
    sponsorships_dir = base_dir / "sponsorships"
    policies = sorted(p.relative_to(communications_dir).as_posix() for p in policies_dir.glob("*.md")) if policies_dir.is_dir() else []
    sponsorships = sorted(p.relative_to(communications_dir).as_posix() for p in sponsorships_dir.glob("*.md")) if sponsorships_dir.is_dir() else []
    return {
        "available": True,
        "source_path": str(communications_dir),
        "layout": layout,
        "charter_path": charter.relative_to(communications_dir).as_posix() if charter.is_file() else None,
        "charter_present": charter.is_file(),
        "policy_docs": policies,
        "sponsorship_docs": sponsorships,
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
    communications_dir: Path | None = DEFAULT_COMMUNICATIONS_DIR,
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

    comms_summary = summarize_communications_repo(communications_dir) if communications_dir is not None else None
    canonical_open_doc = "communications/docs/policies/open-definition.md"
    if comms_summary and comms_summary.get("layout") == "root":
        canonical_open_doc = "communications/policies/open-definition.md"

    state: dict[str, Any] = {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "open_policy": {
            "canonical_doc": canonical_open_doc,
            "allowed_permissive_licenses": ["CC BY", "CC BY-SA", "CC0 / Public Domain", "MIT", "Apache 2.0", "BSD"],
            "excluded_from_open_feeds": ["CC BY-NC", "CC BY-ND", "CC BY-NC-SA", "CC BY-NC-ND", "arXiv non-exclusive"],
        },
        "discord": discord_section,
        "website": summarize_website_directories(website_dir),
    }
    if comms_summary is not None:
        state["communications"] = comms_summary
    return state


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
        "--communications-dir",
        type=Path,
        default=DEFAULT_COMMUNICATIONS_DIR,
        help="Path to local open-neuromorphic/communications checkout.",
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

    state = build_cross_plane_state(
        website_dir=args.website_dir,
        skip_discord=args.skip_discord,
        communications_dir=args.communications_dir,
    )
    out_path = args.out.resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_path, json.dumps(state, indent=2) + "\n")
    size_kb = out_path.stat().st_size / 1024
    print(f"Wrote {out_path} ({size_kb:.1f} KB)")


if __name__ == "__main__":
    main()
