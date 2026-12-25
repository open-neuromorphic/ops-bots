#!/usr/bin/env python3
"""
Strictly read-only cross-plane entity & PII boundary reconciliation audit for ONM.

Compares public website SSOTs:
  - data/governance.toml
  - data/organizations.toml
  - data/site_graph.json
against private institutional memory in onm-library/meta/:
  - entity_glossary.json (validated strictly via models.meta.load_entity_glossary)
  - partner_pipeline.json

Never modifies any files and never prints private emails or Discord snowflake IDs.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from models.meta import EntityEntry, load_entity_glossary

DEFAULT_WEBSITE_DIR = Path("/home/iguana/Projects/WebstormProjects/open-neuromorphic.github.io")
ALLOWED_PUBLIC_EMAILS = {
    "open.neuromorphic@gmail.com",
    "contact@open-neuromorphic.org",
}
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
SNOWFLAKE_RE = re.compile(r"\b\d{17,20}\b")


def _norm_key(value: str) -> str:
    s = value.strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


def _load_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("rb") as f:
        data = tomllib.load(f)
    return data if isinstance(data, dict) else {}


def _first_last_key(value: str) -> str | None:
    tokens = [t for t in re.split(r"[^a-z0-9]+", value.strip().lower()) if t]
    if len(tokens) < 2:
        return None
    return f"{tokens[0]}:{tokens[-1]}"


def _build_glossary_lookup(
    glossary: dict[str, Any],
) -> tuple[dict[str, EntityEntry], dict[str, str], dict[str, str], dict[str, str]]:
    entries: dict[str, EntityEntry] = {}
    alias_to_slug: dict[str, str] = {}
    website_to_glossary: dict[str, str] = {}
    fl_candidates: dict[str, set[str]] = {}
    for slug, val in glossary.items():
        if slug == "known_non_persons" or not isinstance(val, EntityEntry):
            continue
        entries[slug] = val
        alias_to_slug[_norm_key(slug)] = slug
        if val.website_slug and val.website_slug.strip():
            ws = val.website_slug.strip()
            website_to_glossary[ws] = slug
            alias_to_slug[_norm_key(ws)] = slug
        candidates = [
            val.canonical_name,
            *(val.transcript_aliases or []),
            *(val.fathom_names or []),
        ]
        for cand in candidates:
            if cand and cand.strip():
                alias_to_slug.setdefault(_norm_key(cand), slug)
                fl = _first_last_key(cand)
                if fl:
                    fl_candidates.setdefault(fl, set()).add(slug)
        fl_slug = _first_last_key(slug)
        if fl_slug:
            fl_candidates.setdefault(fl_slug, set()).add(slug)
    unique_fl = {k: next(iter(v)) for k, v in fl_candidates.items() if len(v) == 1}
    return entries, alias_to_slug, unique_fl, website_to_glossary


def _audit_pii_boundary(website_dir: Path, glossary_path: Path) -> dict[str, Any]:
    if not glossary_path.is_file():
        return {"checked_files": 0, "private_email_leaks": 0, "private_snowflake_leaks": 0, "flagged_files": []}

    raw_glossary = glossary_path.read_text(encoding="utf-8", errors="ignore")
    private_emails = {e.lower() for e in EMAIL_RE.findall(raw_glossary) if e.lower() not in ALLOWED_PUBLIC_EMAILS}
    private_snowflakes = set(SNOWFLAKE_RE.findall(raw_glossary))

    targets = [
        website_dir / "data" / "governance.toml",
        website_dir / "data" / "organizations.toml",
        website_dir / "data" / "site_graph.json",
    ]
    email_leaks = 0
    snowflake_leaks = 0
    flagged: list[dict[str, Any]] = []
    checked = 0

    for p in targets:
        if not p.is_file():
            continue
        checked += 1
        txt = p.read_text(encoding="utf-8", errors="ignore")
        txt_lower = txt.lower()
        found_emails = sum(1 for em in private_emails if em in txt_lower)
        found_snowflakes = sum(1 for sf in SNOWFLAKE_RE.findall(txt) if sf in private_snowflakes)
        if found_emails or found_snowflakes:
            email_leaks += found_emails
            snowflake_leaks += found_snowflakes
            flagged.append({
                "file": p.relative_to(website_dir).as_posix(),
                "private_email_matches": found_emails,
                "private_snowflake_matches": found_snowflakes,
            })

    return {
        "checked_files": checked,
        "private_email_leaks": email_leaks,
        "private_snowflake_leaks": snowflake_leaks,
        "flagged_files": flagged,
    }


def reconcile_entities(website_dir: Path, meta_dir: Path) -> dict[str, Any]:
    glossary_path = meta_dir / "entity_glossary.json"
    partner_path = meta_dir / "partner_pipeline.json"

    glossary_raw = load_entity_glossary(glossary_path, strict=True) if glossary_path.is_file() else {}
    glossary_entries, alias_to_slug, unique_fl_glossary, website_to_glossary = _build_glossary_lookup(glossary_raw)

    gov = _load_toml(website_dir / "data" / "governance.toml")
    orgs_raw = _load_toml(website_dir / "data" / "organizations.toml")
    sg_path = website_dir / "data" / "site_graph.json"
    site_graph = json.loads(sg_path.read_text(encoding="utf-8")) if sg_path.is_file() else {}
    partner_raw = json.loads(partner_path.read_text(encoding="utf-8")) if partner_path.is_file() else {}

    site_contributors = (site_graph.get("contributors") or {}).get("by_slug") or {}
    site_contrib_slugs = set(site_contributors.keys())
    site_dir_by_slug = {
        entry.get("slug"): entry
        for entry in ((site_graph.get("contributors") or {}).get("directory") or [])
        if isinstance(entry, dict) and entry.get("slug")
    }
    site_name_to_slug: dict[str, str] = {}
    site_fl_candidates: dict[str, set[str]] = {}
    for slug, entry in site_dir_by_slug.items():
        display = str(entry.get("title") or entry.get("name") or "")
        if display:
            site_name_to_slug[_norm_key(display)] = slug
            fl = _first_last_key(display)
            if fl:
                site_fl_candidates.setdefault(fl, set()).add(slug)
        fl_s = _first_last_key(slug)
        if fl_s:
            site_fl_candidates.setdefault(fl_s, set()).add(slug)
    unique_fl_site = {k: next(iter(v)) for k, v in site_fl_candidates.items() if len(v) == 1}

    gov_missing_slug: list[dict[str, Any]] = []
    gov_slug_mismatches: list[dict[str, Any]] = []
    gov_missing_in_glossary: list[dict[str, Any]] = []
    gov_missing_profile: list[str] = []

    for section in ("core_leadership_team", "voting_members", "founders"):
        for item in gov.get(section) or []:
            if not isinstance(item, dict):
                continue
            slug = item.get("slug")
            name = item.get("name")
            if not slug:
                matched = alias_to_slug.get(_norm_key(name or "")) if name else None
                if not matched and name:
                    fl = _first_last_key(name)
                    matched = unique_fl_glossary.get(fl) if fl else None
                gov_missing_slug.append({
                    "section": section,
                    "name": name,
                    "glossary_match": matched,
                })
                continue
            if slug not in site_contrib_slugs and slug not in gov_missing_profile:
                gov_missing_profile.append(slug)
            if slug in glossary_entries or slug in website_to_glossary:
                continue
            resolved = alias_to_slug.get(_norm_key(slug))
            if not resolved and slug in site_dir_by_slug:
                site_name = str(site_dir_by_slug[slug].get("title") or site_dir_by_slug[slug].get("name") or "")
                resolved = alias_to_slug.get(_norm_key(site_name))
                if not resolved and site_name:
                    fl = _first_last_key(site_name)
                    resolved = unique_fl_glossary.get(fl) if fl else None
            if not resolved:
                fl = _first_last_key(slug)
                resolved = unique_fl_glossary.get(fl) if fl else None
            if resolved:
                entry = {"section": section, "website_slug": slug, "glossary_slug": resolved}
                if entry not in gov_slug_mismatches:
                    gov_slug_mismatches.append(entry)
            else:
                gov_missing_in_glossary.append({"section": section, "slug": slug})

    glossary_slug_mismatches: list[dict[str, str]] = []
    glossary_without_site_profile: list[dict[str, str]] = []
    explicit_matched_site_slugs: set[str] = set()
    for g_slug, g_entry in sorted(glossary_entries.items()):
        if g_slug in site_contrib_slugs:
            explicit_matched_site_slugs.add(g_slug)
            continue
        if g_entry.website_slug and g_entry.website_slug in site_contrib_slugs:
            explicit_matched_site_slugs.add(g_entry.website_slug)
            continue
        site_match = site_name_to_slug.get(_norm_key(g_entry.canonical_name)) if g_entry.canonical_name else None
        if not site_match and g_entry.canonical_name:
            fl = _first_last_key(g_entry.canonical_name)
            site_match = unique_fl_site.get(fl) if fl else None
        if not site_match:
            fl = _first_last_key(g_slug)
            site_match = unique_fl_site.get(fl) if fl else None
        if site_match:
            glossary_slug_mismatches.append({
                "glossary_slug": g_slug,
                "website_slug": site_match,
                "canonical_name": g_entry.canonical_name,
            })
        else:
            glossary_without_site_profile.append({
                "glossary_slug": g_slug,
                "canonical_name": g_entry.canonical_name,
                "role": g_entry.role or "",
            })

    matched_site_slugs = explicit_matched_site_slugs | {
        m["website_slug"] for m in glossary_slug_mismatches
    }
    site_contributors_not_in_glossary = sorted(site_contrib_slugs - matched_site_slugs)

    orgs = [o for o in (orgs_raw.get("organizations") or []) if isinstance(o, dict) and o.get("slug")]
    org_by_slug = {o["slug"]: o for o in orgs}
    org_alias_map: dict[str, str] = {}
    for o in orgs:
        org_alias_map[_norm_key(o["slug"])] = o["slug"]
        if o.get("name"):
            org_alias_map[_norm_key(o["name"])] = o["slug"]
        for alias in o.get("aliases") or []:
            org_alias_map[_norm_key(str(alias))] = o["slug"]

    partners = [p for p in (partner_raw.get("partners") or []) if isinstance(p, dict)]
    partners_missing_in_orgs: list[dict[str, Any]] = []
    matched_org_slugs: set[str] = set()
    for p in partners:
        p_slug = str(p.get("slug") or "")
        p_name = str(p.get("organization") or p_slug)
        hit = org_alias_map.get(_norm_key(p_slug)) or org_alias_map.get(_norm_key(p_name))
        if hit:
            matched_org_slugs.add(hit)
        else:
            partners_missing_in_orgs.append({
                "slug": p_slug,
                "organization": p_name,
                "stage": p.get("stage"),
                "website_status": p.get("website_status"),
            })

    orgs_missing_website = sorted(o["slug"] for o in orgs if not o.get("website"))
    orgs_not_in_pipeline = sorted(set(org_by_slug.keys()) - matched_org_slugs)

    pii_audit = _audit_pii_boundary(website_dir, glossary_path)

    return {
        "counts": {
            "glossary_people": len(glossary_entries),
            "website_contributors": len(site_contrib_slugs),
            "website_organizations": len(orgs),
            "partner_pipeline_entries": len(partners),
        },
        "governance": {
            "entries_without_slug": gov_missing_slug,
            "slug_mismatches": gov_slug_mismatches,
            "missing_in_glossary": gov_missing_in_glossary,
            "missing_site_profile": sorted(gov_missing_profile),
        },
        "contributors": {
            "glossary_to_site_slug_mismatches": glossary_slug_mismatches,
            "glossary_without_site_profile": glossary_without_site_profile,
            "site_contributors_not_in_glossary_count": len(site_contributors_not_in_glossary),
            "site_contributors_not_in_glossary": site_contributors_not_in_glossary,
        },
        "organizations": {
            "partners_missing_in_organizations_toml": partners_missing_in_orgs,
            "organizations_missing_website": orgs_missing_website,
            "organizations_not_in_partner_pipeline_count": len(orgs_not_in_pipeline),
            "organizations_not_in_partner_pipeline": orgs_not_in_pipeline,
        },
        "pii_boundary": pii_audit,
    }


def render_markdown(report: dict[str, Any]) -> str:
    c = report["counts"]
    gov = report["governance"]
    contrib = report["contributors"]
    orgs = report["organizations"]
    pii = report["pii_boundary"]

    lines = [
        "# ONM Cross-Plane Entity Reconciliation Report (Read-Only)",
        "",
        f"- **Glossary People:** {c['glossary_people']} | **Website Contributors:** {c['website_contributors']}",
        f"- **Website Organizations (`data/organizations.toml`):** {c['website_organizations']} | **Partner Pipeline:** {c['partner_pipeline_entries']}",
        f"- **PII Boundary Check ({pii['checked_files']} public files):** "
        f"{pii['private_email_leaks']} email leaks, {pii['private_snowflake_leaks']} Discord ID leaks",
        "",
        "## 1. Governance (`data/governance.toml` <-> `entity_glossary.json`)",
    ]
    if gov["entries_without_slug"]:
        for e in gov["entries_without_slug"]:
            lines.append(f"- Missing `slug` in `{e['section']}`: `{e['name']}` (glossary match: `{e['glossary_match']}`)")
    if gov["slug_mismatches"]:
        for m in gov["slug_mismatches"]:
            lines.append(f"- Slug mismatch in `{m['section']}`: website=`{m['website_slug']}` vs glossary=`{m['glossary_slug']}`")
    if gov["missing_in_glossary"]:
        for m in gov["missing_in_glossary"]:
            lines.append(f"- Missing in `entity_glossary.json` (`{m['section']}`): `{m['slug']}`")
    if gov["missing_site_profile"]:
        lines.append(f"- Governance slugs without website contributor profile: {', '.join(gov['missing_site_profile'])}")
    if not any(gov.values()):
        lines.append("- All governance entries aligned.")

    lines += ["", "## 2. Contributors (`data/site_graph.json` <-> `entity_glossary.json`)"]
    if contrib["glossary_to_site_slug_mismatches"]:
        for m in contrib["glossary_to_site_slug_mismatches"]:
            lines.append(f"- Slug mismatch ({m['canonical_name']}): glossary=`{m['glossary_slug']}` vs website=`{m['website_slug']}`")
    if contrib["glossary_without_site_profile"]:
        names = [f"`{e['glossary_slug']}`" for e in contrib["glossary_without_site_profile"]]
        lines.append(f"- Glossary people without website contributor profile ({len(names)}): {', '.join(names)}")
    lines.append(
        f"- Website contributors not yet in `entity_glossary.json`: {contrib['site_contributors_not_in_glossary_count']}"
    )

    lines += ["", "## 3. Organizations (`data/organizations.toml` <-> `partner_pipeline.json`)"]
    if orgs["partners_missing_in_organizations_toml"]:
        for p in orgs["partners_missing_in_organizations_toml"]:
            lines.append(f"- Partner not in `organizations.toml`: `{p['slug']}` ({p['organization']} | stage={p['stage']} | website_status={p['website_status']})")
    if orgs["organizations_missing_website"]:
        lines.append(f"- `organizations.toml` entries missing `website` ({len(orgs['organizations_missing_website'])}): {', '.join(orgs['organizations_missing_website'])}")
    lines.append(
        f"- `organizations.toml` entries not in `partner_pipeline.json`: {orgs['organizations_not_in_partner_pipeline_count']}"
    )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Read-only cross-plane entity & PII reconciliation audit for ONM."
    )
    parser.add_argument("--website-dir", type=Path, default=DEFAULT_WEBSITE_DIR)
    parser.add_argument("--meta-dir", type=Path, default=Path(config.META_DIR))
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of Markdown.")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if PII leaks or governance slug mismatches exist.",
    )
    args = parser.parse_args()

    report = reconcile_entities(website_dir=args.website_dir, meta_dir=args.meta_dir)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_markdown(report), end="")

    if args.strict:
        pii = report["pii_boundary"]
        gov = report["governance"]
        if (
            pii["private_email_leaks"] > 0
            or pii["private_snowflake_leaks"] > 0
            or gov["slug_mismatches"]
            or gov["entries_without_slug"]
        ):
            sys.exit(1)


if __name__ == "__main__":
    main()
