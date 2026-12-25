#!/usr/bin/env python3
"""
Preset-scoped, shareable ONM institutional context bundle generator.

Builds role- and task-tailored bundles (leadership agendas, deep strategy, ONR working
groups, and volunteer mission packs) in portable Markdown (NotebookLM / AI Studio / web
chat friendly) and/or XML, and prints a deterministic Share Audit Receipt proving tier
isolation and PII scrubbing before you share the file.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from unittest.mock import AsyncMock, patch
import xml.etree.ElementTree as ET

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import config
from context_engine.builder import build_bundle, render_markdown_bundle
from context_engine.library_index import ContextLibrary
from models.library import TIER_RANKS
from models.meta import atomic_write_text
from models.requests import ContextBuildRequest
from services.http import close_session

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
ALLOWED_PUBLIC_EMAILS = {
    "open.neuromorphic@gmail.com",
    "contact@open-neuromorphic.org",
}

PRESETS: dict[str, dict[str, Any]] = {
    "core-leadership:agenda": {
        "description": "Core Leadership Team agenda prep (last 45d, shareable, delta + SLA radar).",
        "max_tier": "ec",
        "profile": "compact",
        "discord": "all",
        "transcripts": "all",
        "github": "all",
        "github_mode": "activity",
        "since": "45d",
        "intent": "agenda",
        "default_shareable": True,
    },
    "core-leadership:strategy": {
        "description": "Full Core Leadership Team strategic archive (shareable).",
        "max_tier": "ec",
        "profile": "compact",
        "discord": "all",
        "transcripts": "all",
        "github": "all",
        "github_mode": "docs",
        "since": None,
        "intent": "deep-analysis",
        "default_shareable": True,
    },
    "leadership:agenda": {
        "description": "Alias for core-leadership:agenda.",
        "max_tier": "ec",
        "profile": "compact",
        "discord": "all",
        "transcripts": "all",
        "github": "all",
        "github_mode": "activity",
        "since": "45d",
        "intent": "agenda",
        "default_shareable": True,
    },
    "leadership:strategy": {
        "description": "Alias for core-leadership:strategy.",
        "max_tier": "ec",
        "profile": "compact",
        "discord": "all",
        "transcripts": "all",
        "github": "all",
        "github_mode": "docs",
        "since": None,
        "intent": "deep-analysis",
        "default_shareable": True,
    },
    "onr:working-group": {
        "description": "ONR working-group / partner-lead pack (last 90d, onr_dev tier, shareable).",
        "max_tier": "onr_dev",
        "profile": "compact",
        "discord": "research-reviewers,research",
        "transcripts": "onr-meeting",
        "github": "all",
        "github_mode": "docs",
        "since": "90d",
        "intent": "agenda",
        "default_shareable": True,
    },
    "volunteer:curation": {
        "description": "Hardware/Software curation mission pack (last 90d, volunteer tier, shareable).",
        "max_tier": "volunteer",
        "profile": "compact",
        "discord": "hardware-software-curation,tech-contributors,hardware",
        "transcripts": "volunteer-meeting",
        "github": "all",
        "github_mode": "docs",
        "since": "90d",
        "intent": "volunteer-onboarding",
        "default_shareable": True,
    },
    "volunteer:events-z2s": {
        "description": "Events & Zero to Silicon mission pack (last 90d, volunteer tier, shareable).",
        "max_tier": "volunteer",
        "profile": "compact",
        "discord": "event-coordination,educational-resources,content-development",
        "transcripts": "volunteer-meeting",
        "github": "all",
        "github_mode": "docs",
        "since": "90d",
        "intent": "volunteer-onboarding",
        "default_shareable": True,
    },
    "full-core-leadership": {
        "description": "Unredacted internal operator Core Leadership archive (do NOT share externally).",
        "max_tier": "ec",
        "profile": "compact",
        "discord": "all",
        "transcripts": "all",
        "github": "all",
        "github_mode": "docs",
        "since": None,
        "intent": "deep-analysis",
        "default_shareable": False,
    },
    "full-ec": {
        "description": "Alias for full-core-leadership.",
        "max_tier": "ec",
        "profile": "compact",
        "discord": "all",
        "transcripts": "all",
        "github": "all",
        "github_mode": "docs",
        "since": None,
        "intent": "deep-analysis",
        "default_shareable": False,
    },
}


def copy_file_to_clipboard(file_path: Path) -> tuple[bool, str]:
    if not sys.platform.startswith("linux"):
        return False, f"unsupported platform: {sys.platform}"
    uri = f"{file_path.resolve().as_uri()}\r\n".encode("utf-8")
    wl, x11 = bool(os.environ.get("WAYLAND_DISPLAY")), bool(os.environ.get("DISPLAY"))
    cmds: list[tuple[list[str], str]] = []
    if wl and shutil.which("wl-copy"):
        cmds.append((["wl-copy", "--type", "text/uri-list"], "wl-copy"))
    if x11 and shutil.which("xclip"):
        cmds.append((["xclip", "-selection", "clipboard", "-t", "text/uri-list", "-i"], "xclip"))
    if not cmds:
        if not wl and not x11:
            return False, "no display server (WAYLAND_DISPLAY/DISPLAY)"
        return False, f"install {'wl-clipboard' if wl else 'xclip'}"
    err = "unknown error"
    for cmd, lbl in cmds:
        try:
            r = subprocess.run(cmd, input=uri, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
            if r.returncode == 0:
                return True, lbl
            err = f"{lbl} exited with code {r.returncode}"
        except Exception as exc:
            err = f"{lbl} failed ({exc})"
    return False, err


def _load_private_emails() -> set[str]:
    glossary_p = Path(config.META_DIR) / "entity_glossary.json"
    if not glossary_p.is_file():
        return set()
    raw = glossary_p.read_text(encoding="utf-8", errors="ignore")
    return {e.lower() for e in EMAIL_RE.findall(raw) if e.lower() not in ALLOWED_PUBLIC_EMAILS}


def compute_share_receipt(
    *,
    preset_name: str,
    max_tier: str,
    shareable: bool,
    xml_str: str,
    md_str: str | None,
    lib: ContextLibrary,
    written_files: list[str],
    primary_bytes: int,
) -> dict[str, Any]:
    xml_ok = False
    meeting_titles: list[str] = []
    channel_slugs: list[str] = []
    glossary_text = ""

    try:
        root = ET.fromstring(xml_str)
        xml_ok = True
        op = root.find("operational_data")
        if op is not None:
            mt = op.find("meeting_transcripts")
            if mt is not None:
                meeting_titles = [
                    f"{t.attrib.get('date', '')}: {t.attrib.get('title') or t.attrib.get('id', '')}".strip(": ")
                    for t in mt.findall("transcript")
                ]
            dc = op.find("discord_channels")
            if dc is not None:
                channel_slugs = sorted({c.attrib.get("id", "").split(":")[1] for c in dc.findall("channel") if ":" in c.attrib.get("id", "")})
        gl = root.find("entity_glossary")
        if gl is not None:
            glossary_text = gl.text or ""
    except ET.ParseError:
        xml_ok = False

    max_rank = TIER_RANKS.get(max_tier, TIER_RANKS["ec"])
    excluded_higher_tier = sum(
        1 for e in lib.entries.values()
        if not e.excluded and TIER_RANKS.get(e.audience_tier, TIER_RANKS["ec"]) > max_rank
    )
    excluded_uncategorized = sum(
        1 for e in lib.entries.values()
        if not e.excluded and e.category_tag == "uncategorized" and (
            TIER_RANKS.get(e.audience_tier, TIER_RANKS["ec"]) > max_rank
            or preset_name not in ("core-leadership:agenda", "core-leadership:strategy", "full-core-leadership", "leadership:agenda", "leadership:strategy", "full-ec")
        )
    )

    scrub_expected = (max_tier != "ec") or shareable
    private_emails = _load_private_emails()
    check_text = (xml_str + "\n" + (md_str or "")).lower()
    email_leaks = sum(1 for em in private_emails if em in check_text) if scrub_expected else 0
    internal_notes_stripped = ('"notes":' not in glossary_text) if scrub_expected else True

    return {
        "preset": preset_name,
        "max_tier": max_tier,
        "shareable": shareable,
        "written_files": written_files,
        "size_bytes": primary_bytes,
        "est_tokens": (len(md_str) if md_str is not None else len(xml_str)) // 4,
        "included_meetings_count": len(meeting_titles),
        "included_meetings": meeting_titles[:25],
        "included_channels": channel_slugs,
        "excluded_higher_tier_count": excluded_higher_tier,
        "excluded_uncategorized_count": excluded_uncategorized,
        "xml_well_formed": xml_ok,
        "private_email_leaks": email_leaks,
        "internal_notes_stripped": internal_notes_stripped,
        "ok": xml_ok and email_leaks == 0 and internal_notes_stripped,
    }


def _print_receipt(receipt: dict[str, Any], clip_result: tuple[bool, str] | None = None) -> None:
    status = "PASS" if receipt["ok"] else "FAIL"
    print(f"\nONM Library Bundle [{receipt['preset']}] — Share Audit Receipt [{status}]")
    print(f"  Tier / Mode    tier={receipt['max_tier']}  |  shareable={receipt['shareable']}")
    print(f"  Size / Tokens  {receipt['size_bytes']/1024:.1f} KB  |  ~{receipt['est_tokens']:,} est. tokens")
    for fp in receipt["written_files"]:
        print(f"  Output         {fp}")
    print(f"  Meetings ({receipt['included_meetings_count']}): " + (", ".join(receipt["included_meetings"][:8]) or "(none)"))
    if receipt["included_meetings_count"] > 8:
        print(f"                 ... +{receipt['included_meetings_count'] - 8} more")
    print(f"  Channels ({len(receipt['included_channels'])}): " + (", ".join(receipt["included_channels"]) or "(none)"))
    print(
        f"  Excluded       higher_tier={receipt['excluded_higher_tier_count']}  |  "
        f"uncategorized={receipt['excluded_uncategorized_count']}"
    )
    print(
        f"  Privacy Check  xml_ok={receipt['xml_well_formed']}  |  "
        f"private_email_leaks={receipt['private_email_leaks']}  |  "
        f"internal_notes_stripped={receipt['internal_notes_stripped']}"
    )
    if clip_result is not None:
        copied, detail = clip_result
        print(f"  Clipboard      {'Copied file via ' + detail if copied else 'Skipped (' + detail + ')'}")
    print()


async def build_preset_bundle(
    *,
    preset_name: str,
    since_override: str | None = None,
    output_format: str = "md",
    shareable_override: bool | None = None,
    include_github: bool = False,
    out_path: str | None = None,
    lib: ContextLibrary | None = None,
) -> dict[str, Any]:
    preset = PRESETS[preset_name]
    max_tier = preset["max_tier"]
    shareable = preset["default_shareable"] if shareable_override is None else bool(shareable_override)
    if since_override is not None:
        since_val = None if since_override.lower() == "all" else since_override
    else:
        since_val = preset["since"]

    github_val = preset["github"] if include_github else ""
    req = ContextBuildRequest(
        profile=preset["profile"],
        discord=preset["discord"],
        transcripts=preset["transcripts"],
        github=github_val,
        github_mode=preset["github_mode"],
        since=since_val,
        max_tier=max_tier,
        shareable=shareable,
        intent=preset["intent"],
        output_format="xml",
    )

    active_lib = lib or ContextLibrary()
    orig_art = config.ARTIFACTS_DIR
    written_files: list[str] = []
    md_str: str | None = None

    try:
        with tempfile.TemporaryDirectory(prefix="onm_preset_bundle_") as tmp_art:
            config.ARTIFACTS_DIR = tmp_art
            try:
                if include_github:
                    xml_str, _, _ = await build_bundle(req, caller_name=f"preset:{preset_name}", lib=active_lib)
                else:
                    with patch("context_engine.builder.search_issues", AsyncMock(return_value=[])):
                        xml_str, _, _ = await build_bundle(req, caller_name=f"preset:{preset_name}", lib=active_lib)
            finally:
                config.ARTIFACTS_DIR = orig_art

        if output_format in ("md", "both"):
            md_str = await asyncio.to_thread(render_markdown_bundle, xml_str)

        slug = preset_name.replace(":", "_")
        default_dir = Path(config.ARTIFACTS_DIR) / "bundles"
        default_dir.mkdir(parents=True, exist_ok=True)
        base_out = Path(out_path).resolve() if out_path else (default_dir / f"onm_bundle_{slug}.md")
        base_out.parent.mkdir(parents=True, exist_ok=True)

        if output_format == "md":
            target = base_out if base_out.suffix == ".md" else base_out.with_suffix(".md")
            atomic_write_text(target, md_str or "")
            written_files.append(str(target))
            primary_bytes = target.stat().st_size
        elif output_format == "xml":
            target = base_out if base_out.suffix == ".xml" else base_out.with_suffix(".xml")
            atomic_write_text(target, xml_str)
            written_files.append(str(target))
            primary_bytes = target.stat().st_size
        else:
            md_target = base_out.with_suffix(".md")
            xml_target = base_out.with_suffix(".xml")
            atomic_write_text(md_target, md_str or "")
            atomic_write_text(xml_target, xml_str)
            written_files.extend([str(md_target), str(xml_target)])
            primary_bytes = md_target.stat().st_size

        return compute_share_receipt(
            preset_name=preset_name,
            max_tier=max_tier,
            shareable=shareable,
            xml_str=xml_str,
            md_str=md_str,
            lib=active_lib,
            written_files=written_files,
            primary_bytes=primary_bytes,
        )
    finally:
        await close_session()


def main() -> None:
    preset_lines = "\n".join(f"  {k:<22} {v['description']}" for k, v in PRESETS.items())
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Build role- and task-scoped ONM institutional context bundles with a Share Audit Receipt.",
        epilog=f"PRESETS:\n{preset_lines}\n\nEXAMPLES:\n"
               "  .venv/bin/python ops/build_library_bundle.py --preset leadership:agenda --github\n"
               "  .venv/bin/python ops/build_library_bundle.py --preset volunteer:curation\n"
               "  .venv/bin/python ops/build_library_bundle.py --preset onr:working-group --format both\n",
    )
    parser.add_argument("--preset", choices=sorted(PRESETS.keys()), default="core-leadership:agenda")
    parser.add_argument("--since", type=str, default=None, help="Override lookback (e.g., 30d, 2026-10-01, or 'all').")
    parser.add_argument("--format", choices=["md", "xml", "both"], default="md", help="Output format (default: md for NotebookLM/AI Studio).")
    parser.add_argument("--shareable", action=argparse.BooleanOptionalAction, default=None, help="Strip internal operator notes and private emails.")
    parser.add_argument("--github", action=argparse.BooleanOptionalAction, default=False, help="Include live GitHub docs/activity & open PR/issue SLA radar (default: off).")
    parser.add_argument("--clipboard", action=argparse.BooleanOptionalAction, default=True, help="Copy primary output file URI to Linux clipboard (default: on).")
    parser.add_argument("-o", "--out", type=str, default=None, help="Override output file path.")
    parser.add_argument("--json-receipt", action="store_true", help="Print the Share Audit Receipt as JSON.")
    args = parser.parse_args()

    receipt = asyncio.run(
        build_preset_bundle(
            preset_name=args.preset,
            since_override=args.since,
            output_format=args.format,
            shareable_override=args.shareable,
            include_github=bool(args.github),
            out_path=args.out,
        )
    )
    clip_res = None
    if args.clipboard and receipt["written_files"]:
        clip_res = copy_file_to_clipboard(Path(receipt["written_files"][0]))

    if args.json_receipt:
        print(json.dumps({**receipt, "clipboard": clip_res}, indent=2))
    else:
        _print_receipt(receipt, clip_result=clip_res)

    if not receipt["ok"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
