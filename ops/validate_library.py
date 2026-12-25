#!/usr/bin/env python3
"""
Strictly read-only integrity & output validation suite for ONM Institutional Memory (onm-library).

Validates:
1. library.json Pydantic schema, path existence, non-zero file sizes, and token_count coverage.
2. meta/ schemas (entity_glossary, threads_ledger, cross_plane_state, partner_pipeline,
   gdrive_index) and guide_context.md output quality.
3. artifacts/summaries/*.md YAML frontmatter, body quality, and LLM leakage checks.
4. Optional --test-bundles: generates temp public/onr_dev/ec XML bundles via context_engine
   and validates XML well-formedness, required sections, and zero PII/tier leaks.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any
import xml.etree.ElementTree as ET

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from models.library import LibraryEntry
from models.meta import load_entity_glossary, load_threads_ledger
from pipeline.summarize.guide import validate_guide_content

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
ALLOWED_PUBLIC_EMAILS = {
    "open.neuromorphic@gmail.com",
    "contact@open-neuromorphic.org",
}
LEAKAGE_PATTERNS = (
    re.compile(r"do not include any extra text outside of the json", re.IGNORECASE),
    re.compile(r"^\s*wait\s*[-—]\s*no!", re.IGNORECASE),
)
STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _resolve_path(raw: str | None, library_dir: Path) -> Path | None:
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return p
    return library_dir / p


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    clean = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not clean.startswith("---\n"):
        return {}, clean
    end = clean.find("\n---", 4)
    if end == -1:
        return {}, clean
    fm_block = clean[4:end]
    body = clean[end + 4:].lstrip("\n")
    fm: dict[str, str] = {}
    for line in fm_block.splitlines():
        if ":" in line and not line.startswith((" ", "\t", "-")):
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip().strip('"').strip("'")
    return fm, body


def validate_library(library_dir: Path, test_bundles: bool = False) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []

    lib_path = library_dir / "library.json"
    meta_dir = library_dir / "meta"
    summaries_dir = library_dir / "artifacts" / "summaries"

    # 1. library.json schema & referential integrity
    lib_stats: dict[str, Any] = {
        "total_entries": 0,
        "active_entries": 0,
        "excluded_entries": 0,
        "malformed_entries": 0,
        "non_iso_dates": [],
        "broken_source_paths": [],
        "empty_source_files": [],
        "broken_summary_paths": [],
        "missing_summary_count": 0,
        "stale_summary_count": 0,
        "token_count_populated": 0,
        "total_tokens": 0,
        "by_source_type": {},
        "by_tier": {},
        "by_prompt_version": {},
    }
    referenced_summaries: set[Path] = set()
    valid_entries: dict[str, LibraryEntry] = {}

    if not lib_path.is_file():
        errors.append(f"Missing library index: {lib_path}")
    else:
        try:
            raw_lib = json.loads(lib_path.read_text(encoding="utf-8"))
            if not isinstance(raw_lib, dict):
                errors.append("library.json root must be a JSON object")
                raw_lib = {}
        except Exception as exc:
            errors.append(f"library.json parse error: {exc}")
            raw_lib = {}

        by_type: Counter[str] = Counter()
        by_tier: Counter[str] = Counter()
        by_pv: Counter[str] = Counter()
        lib_stats["total_entries"] = len(raw_lib)

        for eid, raw_entry in raw_lib.items():
            raw_date = raw_entry.get("date") if isinstance(raw_entry, dict) else None
            if not isinstance(raw_date, str) or not STRICT_ISO_DATE_RE.match(raw_date):
                lib_stats["non_iso_dates"].append(f"{eid}:{raw_date!r}")
            try:
                entry = LibraryEntry.model_validate(raw_entry)
            except Exception as exc:
                lib_stats["malformed_entries"] += 1
                errors.append(f"Malformed LibraryEntry '{eid}': {exc}")
                continue
            valid_entries[eid] = entry
            by_type[entry.source_type] += 1
            by_tier[entry.audience_tier] += 1
            if entry.excluded:
                lib_stats["excluded_entries"] += 1
                continue
            lib_stats["active_entries"] += 1

            src_p = _resolve_path(entry.source_path, library_dir)
            if src_p is not None:
                if not src_p.is_file():
                    lib_stats["broken_source_paths"].append(eid)
                elif src_p.stat().st_size == 0:
                    lib_stats["empty_source_files"].append(eid)

            if entry.token_count is not None and entry.token_count > 0:
                lib_stats["token_count_populated"] += 1
                lib_stats["total_tokens"] += int(entry.token_count)

            sum_p = _resolve_path(entry.summary_path, library_dir)
            if sum_p is None:
                lib_stats["missing_summary_count"] += 1
            else:
                referenced_summaries.add(sum_p.resolve())
                if not sum_p.is_file():
                    lib_stats["broken_summary_paths"].append(eid)
                if entry.content_hash and entry.summary_source_hash and entry.content_hash != entry.summary_source_hash:
                    lib_stats["stale_summary_count"] += 1
                by_pv[entry.summary_prompt_version or "v1/unset"] += 1

        lib_stats["by_source_type"] = dict(by_type)
        lib_stats["by_tier"] = dict(by_tier)
        lib_stats["by_prompt_version"] = dict(by_pv)

        if lib_stats["non_iso_dates"]:
            errors.append(f"{len(lib_stats['non_iso_dates'])} library.json entries have non-ISO dates (expected YYYY-MM-DD): {lib_stats['non_iso_dates'][:5]}")
        if lib_stats["broken_source_paths"]:
            errors.append(f"{len(lib_stats['broken_source_paths'])} active entries have missing source_path")
        if lib_stats["broken_summary_paths"]:
            errors.append(f"{len(lib_stats['broken_summary_paths'])} active entries have missing summary_path")
        if lib_stats["empty_source_files"]:
            warnings.append(f"{len(lib_stats['empty_source_files'])} active entries point to 0-byte source files")
        if lib_stats["active_entries"] > 0 and lib_stats["token_count_populated"] < lib_stats["active_entries"]:
            missing_tok = lib_stats["active_entries"] - lib_stats["token_count_populated"]
            warnings.append(f"{missing_tok} active entries missing token_count in library.json")

    # 2. meta/ validation
    meta_report: dict[str, Any] = {}
    private_emails: set[str] = set()

    glossary_p = meta_dir / "entity_glossary.json"
    if glossary_p.is_file():
        try:
            g = load_entity_glossary(glossary_p, strict=True)
            meta_report["entity_glossary"] = {"ok": True, "people": sum(1 for k in g if k != "known_non_persons")}
            raw_g = glossary_p.read_text(encoding="utf-8", errors="ignore")
            private_emails = {e.lower() for e in EMAIL_RE.findall(raw_g) if e.lower() not in ALLOWED_PUBLIC_EMAILS}
        except Exception as exc:
            meta_report["entity_glossary"] = {"ok": False, "error": str(exc)}
            errors.append(f"entity_glossary.json strict validation failed: {exc}")
    else:
        meta_report["entity_glossary"] = {"ok": False, "error": "missing"}
        warnings.append("meta/entity_glossary.json missing")

    threads_p = meta_dir / "threads_ledger.json"
    if threads_p.is_file():
        try:
            tl = load_threads_ledger(threads_p, strict=True)
            bad_tl_dates = []
            for tid, tentry in tl.items():
                if tentry.last_updated and not STRICT_ISO_DATE_RE.match(tentry.last_updated):
                    bad_tl_dates.append(f"{tid}.last_updated={tentry.last_updated!r}")
                for h in tentry.history or []:
                    if h.date and not STRICT_ISO_DATE_RE.match(h.date):
                        bad_tl_dates.append(f"{tid}.history={h.date!r}")
            meta_report["threads_ledger"] = {"ok": len(bad_tl_dates) == 0, "threads": len(tl), "non_iso_dates": bad_tl_dates}
            if bad_tl_dates:
                errors.append(f"threads_ledger.json has non-ISO dates: {bad_tl_dates[:5]}")
        except Exception as exc:
            meta_report["threads_ledger"] = {"ok": False, "error": str(exc)}
            errors.append(f"threads_ledger.json strict validation failed: {exc}")
    else:
        meta_report["threads_ledger"] = {"ok": False, "error": "missing"}
        warnings.append("meta/threads_ledger.json missing")

    guide_p = meta_dir / "guide_context.md"
    if guide_p.is_file():
        g_ok, g_reason = validate_guide_content(guide_p.read_text(encoding="utf-8", errors="ignore"))
        meta_report["guide_context"] = {"ok": g_ok, "bytes": guide_p.stat().st_size, "detail": g_reason}
        if not g_ok:
            errors.append(f"meta/guide_context.md invalid: {g_reason}")
    else:
        meta_report["guide_context"] = {"ok": False, "detail": "missing"}
        warnings.append("meta/guide_context.md missing")

    cp_p = meta_dir / "cross_plane_state.json"
    if cp_p.is_file():
        try:
            cp = json.loads(cp_p.read_text(encoding="utf-8"))
            gen = cp.get("generated_at")
            age_h = None
            if gen:
                dt = datetime.fromisoformat(gen.replace("Z", "+00:00"))
                age_h = round((datetime.now(timezone.utc) - dt).total_seconds() / 3600, 1)
            sv = cp.get("schema_version")
            meta_report["cross_plane_state"] = {"ok": True, "schema_version": sv, "age_hours": age_h}
            if sv is None or int(sv) < 2:
                warnings.append(f"cross_plane_state.json is legacy schema v{sv}")
            if age_h is not None and age_h > 168:
                warnings.append(f"cross_plane_state.json is stale ({age_h}h old)")
        except Exception as exc:
            meta_report["cross_plane_state"] = {"ok": False, "error": str(exc)}
            errors.append(f"cross_plane_state.json invalid: {exc}")

    for fname, req_key in (("partner_pipeline.json", "partners"), ("gdrive_index.json", "key_assets")):
        fp = meta_dir / fname
        if fp.is_file():
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                has_key = isinstance(data, dict) and req_key in data
                meta_report[fname[:-5]] = {"ok": has_key, "items": len(data.get(req_key) or [])}
                if not has_key:
                    errors.append(f"meta/{fname} missing required key '{req_key}'")
            except Exception as exc:
                meta_report[fname[:-5]] = {"ok": False, "error": str(exc)}
                errors.append(f"meta/{fname} invalid JSON: {exc}")

    # 3. Summary output quality validation
    summary_report: dict[str, Any] = {
        "checked": 0,
        "missing_frontmatter": [],
        "non_iso_source_dates": [],
        "suspicious_content": [],
        "short_summaries": [],
        "orphaned_files": [],
    }
    if summaries_dir.is_dir():
        for sp in sorted(summaries_dir.glob("*.md")):
            resolved = sp.resolve()
            if referenced_summaries and resolved not in referenced_summaries:
                summary_report["orphaned_files"].append(sp.name)
            summary_report["checked"] += 1
            txt = sp.read_text(encoding="utf-8", errors="ignore")
            fm, body = _split_frontmatter(txt)
            if not fm or not {"source_id", "audience_tier"}.issubset(fm.keys()):
                summary_report["missing_frontmatter"].append(sp.name)
            s_date = fm.get("source_date")
            if s_date and not STRICT_ISO_DATE_RE.match(s_date):
                summary_report["non_iso_source_dates"].append(f"{sp.name}:{s_date!r}")
            stripped_body = body.strip()
            is_bypass = "bypass" in (fm.get("model_used") or "").lower()
            if not stripped_body or (not is_bypass and len(stripped_body) < 80):
                summary_report["short_summaries"].append(sp.name)
            if (stripped_body.startswith("{") and stripped_body.endswith("}")) or any(p.search(stripped_body) for p in LEAKAGE_PATTERNS):
                summary_report["suspicious_content"].append(sp.name)

        if summary_report["non_iso_source_dates"]:
            errors.append(f"{len(summary_report['non_iso_source_dates'])} summaries have non-ISO source_date: {summary_report['non_iso_source_dates'][:5]}")
        if summary_report["suspicious_content"]:
            errors.append(f"{len(summary_report['suspicious_content'])} summaries contain raw JSON or LLM meta-leakage")
        if summary_report["missing_frontmatter"]:
            warnings.append(f"{len(summary_report['missing_frontmatter'])} summaries missing standard YAML frontmatter")
        if summary_report["orphaned_files"]:
            warnings.append(f"{len(summary_report['orphaned_files'])} summary files in artifacts/summaries/ not referenced in library.json")

    # 4. Optional live Context Engine XML bundle output validation
    bundle_report: dict[str, Any] = {}
    if test_bundles and lib_path.is_file():
        bundle_report = _validate_bundle_outputs(library_dir, private_emails, errors)

    return {
        "ok": len(errors) == 0,
        "library_dir": str(library_dir),
        "errors": errors,
        "warnings": warnings,
        "library": lib_stats,
        "meta": meta_report,
        "summaries": summary_report,
        "bundles": bundle_report,
    }


def _validate_bundle_outputs(
    library_dir: Path,
    private_emails: set[str],
    errors: list[str],
) -> dict[str, Any]:
    from context_engine.builder import build_bundle, render_markdown_bundle
    from context_engine.library_index import ContextLibrary
    from models.requests import ContextBuildRequest
    from services.http import close_session

    orig_base = config.LIBRARY_BASE_DIR
    orig_meta = config.META_DIR
    orig_art = config.ARTIFACTS_DIR
    orig_sum = config.SUMMARIES_DIR
    orig_inst = ContextLibrary._instance

    async def _run_all_tiers(lib: ContextLibrary) -> dict[str, Any]:
        tier_results: dict[str, Any] = {}
        try:
            for tier in ("public", "onr_dev", "ec"):
                req = ContextBuildRequest(
                    profile="compact",
                    discord="all",
                    transcripts="all",
                    github="",
                    max_tier=tier,
                    dry_run=False,
                    out=None,
                )
                xml_str, _, size_bytes = await build_bundle(req, caller_name="validator", lib=lib)
                tier_info: dict[str, Any] = {
                    "bytes": size_bytes,
                    "est_tokens": len(xml_str) // 4,
                    "well_formed_xml": False,
                    "private_email_leaks": 0,
                    "transcripts_missing_meta": 0,
                    "sections": [],
                }
                try:
                    root = ET.fromstring(xml_str)
                    tier_info["well_formed_xml"] = True
                    tier_info["sections"] = [child.tag for child in root]
                    for req_tag in ("system_directive", "agenda_briefing"):
                        if req_tag not in tier_info["sections"]:
                            errors.append(f"Tier '{tier}' bundle missing required section <{req_tag}>")
                    missing_meta = 0
                    for tr in root.findall(".//meeting_transcripts/transcript"):
                        if not (tr.attrib.get("title") or "").strip() or not (tr.attrib.get("source_id") or "").strip():
                            missing_meta += 1
                    tier_info["transcripts_missing_meta"] = missing_meta
                    if missing_meta > 0:
                        errors.append(f"Tier '{tier}' bundle has {missing_meta} <transcript> tag(s) missing title or source_id")
                except ET.ParseError as exc:
                    errors.append(f"Bundle XML parse error for tier '{tier}': {exc}")

                if tier != "ec":
                    low = xml_str.lower()
                    leaks = sum(1 for em in private_emails if em in low)
                    tier_info["private_email_leaks"] = leaks
                    if leaks > 0:
                        errors.append(f"Tier '{tier}' bundle leaked {leaks} private email address(es) from entity_glossary.json")
                    if "<threads_ledger>" in xml_str:
                        errors.append(f"Tier '{tier}' bundle leaked EC-only <threads_ledger>")
                    if "<gdrive_index>" in xml_str:
                        errors.append(f"Tier '{tier}' bundle leaked EC-only <gdrive_index>")
                else:
                    for req_tag in ("metadata", "entity_glossary", "operational_data"):
                        if req_tag not in tier_info["sections"]:
                            errors.append(f"EC bundle missing required section <{req_tag}>")
                tier_results[tier] = tier_info

            # Validate shareable EC export + Markdown rendering
            share_req = ContextBuildRequest(
                profile="compact",
                discord="all",
                transcripts="all",
                github="",
                max_tier="ec",
                shareable=True,
                intent="agenda",
                output_format="xml",
            )
            share_xml, _, share_bytes = await build_bundle(share_req, caller_name="validator", lib=lib)
            share_md = render_markdown_bundle(share_xml)
            share_root = ET.fromstring(share_xml)
            gl_node = share_root.find("entity_glossary")
            gl_text = gl_node.text if gl_node is not None and gl_node.text else ""
            notes_leaked = '"notes":' in gl_text
            share_low = (share_xml + "\n" + share_md).lower()
            share_leaks = sum(1 for em in private_emails if em in share_low)
            md_ok = "# ONM Context Bundle" in share_md and "## System Directive" in share_md
            if notes_leaked:
                errors.append("Shareable EC bundle leaked internal 'notes' inside <entity_glossary>")
            if share_leaks > 0:
                errors.append(f"Shareable EC bundle leaked {share_leaks} private email address(es)")
            if not md_ok:
                errors.append("Markdown rendering of shareable EC bundle missing required headings")
            tier_results["ec_shareable"] = {
                "bytes": share_bytes,
                "est_tokens": len(share_md) // 4,
                "well_formed_xml": True,
                "private_email_leaks": share_leaks,
                "internal_notes_stripped": not notes_leaked,
                "markdown_ok": md_ok,
                "sections": [child.tag for child in share_root],
            }
        finally:
            await close_session()
        return tier_results

    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="onm_validate_bundles_") as tmp_art:
        try:
            config.LIBRARY_BASE_DIR = str(library_dir)
            config.META_DIR = str(library_dir / "meta")
            config.ARTIFACTS_DIR = tmp_art
            config.SUMMARIES_DIR = str(library_dir / "artifacts" / "summaries")
            ContextLibrary._instance = None
            lib = ContextLibrary()
            results = asyncio.run(_run_all_tiers(lib))
        finally:
            config.LIBRARY_BASE_DIR = orig_base
            config.META_DIR = orig_meta
            config.ARTIFACTS_DIR = orig_art
            config.SUMMARIES_DIR = orig_sum
            ContextLibrary._instance = orig_inst
    return results


def render_markdown(report: dict[str, Any]) -> str:
    status = "PASS" if report["ok"] else "FAIL"
    lib = report["library"]
    sums = report["summaries"]
    lines = [
        f"# ONM Library Validation Report [{status}]",
        "",
        f"- **Library:** `{report['library_dir']}`",
        f"- **Entries:** {lib['active_entries']} active / {lib['total_entries']} total "
        f"(tokens populated: {lib['token_count_populated']}/{lib['active_entries']}, total ~{lib['total_tokens']:,} tokens)",
        f"- **Summaries:** {sums['checked']} files checked | missing_fm={len(sums['missing_frontmatter'])} | "
        f"short={len(sums['short_summaries'])} | suspicious={len(sums['suspicious_content'])} | orphaned={len(sums['orphaned_files'])}",
        f"- **Prompt versions:** {lib['by_prompt_version']}",
        f"- **Errors:** {len(report['errors'])} | **Warnings:** {len(report['warnings'])}",
    ]
    if report["meta"]:
        lines += ["", "## Meta Health"]
        for k, v in report["meta"].items():
            lines.append(f"- `{k}`: {v}")
    if report["bundles"]:
        lines += ["", "## Output Bundle Validation (`context_engine`)"]
        for tier, info in report["bundles"].items():
            lines.append(
                f"- `{tier}`: xml_ok={info['well_formed_xml']} | {info['bytes']/1024:.1f} KB (~{info['est_tokens']:,} tokens) | "
                f"email_leaks={info['private_email_leaks']} | sections={info['sections']}"
            )
    if report["errors"]:
        lines += ["", "## Errors"]
        lines.extend(f"- {e}" for e in report["errors"])
    if report["warnings"]:
        lines += ["", "## Warnings"]
        lines.extend(f"- {w}" for w in report["warnings"])
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Read-only integrity & output validation suite for onm-library."
    )
    parser.add_argument("--library-dir", type=Path, default=Path(config.LIBRARY_BASE_DIR))
    parser.add_argument("--test-bundles", action="store_true", help="Build temp public/onr_dev/ec XML bundles and validate XML + tier isolation.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any errors (or warnings when combined with --fail-on-warnings) exist.")
    args = parser.parse_args()

    report = validate_library(library_dir=args.library_dir, test_bundles=args.test_bundles)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_markdown(report), end="")

    if args.strict and not report["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
