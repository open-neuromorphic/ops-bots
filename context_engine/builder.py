import asyncio
import os
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from datetime import datetime, timezone
from typing import Callable, Awaitable
import config
from models.library import TIER_RANKS, max_tier_rank, normalize_audience_tier
from models.meta import atomic_write_text
from context_engine.library_index import ContextLibrary
from context_engine.sources.github_source import fetch_github_content
from context_engine.sources.transcript_source import fetch_transcripts
from context_engine.sources.discord_source import fetch_discord_history
from context_engine.formatter import scan_and_redact, escape_xml, cdata_wrap
from models.requests import ContextBuildRequest
from services.cache import get as cache_get, put as cache_put, is_expired
from services.github import search_issues
from services.entity_lookup import resolve_github_author
from utils.time_utils import parse_since_utc

_INTENT_STARTER_PROMPTS: dict[str, list[str]] = {
    "agenda": [
        "Draft the next meeting agenda ordered by urgency: (1) items in `<since_last_meeting>`, (2) GitHub PRs/issues marked `overdue_7d` or `overdue_72h`, (3) unresolved action items with owners, and (4) decisions needed from the Core Leadership Team or working group.",
        "Build a table of open commitments extracted from the latest meetings and Discord threads: `Owner | Commitment | Source ID | Current Status / Blocker`.",
        "List every open question or deferred topic that still lacks a decision, and propose 2 concrete options with trade-offs for each.",
    ],
    "deep-analysis": [
        "Synthesize the strategic arc across the last 6 months: separate ratified decisions from tentative proposals, cite `<transcript source_id=\"...\">` and `gh:<repo>:(pr|issue):<n>`, and highlight any contradictions or drifted commitments.",
        "Identify the top 5 cross-plane bottlenecks spanning governance (`communications`), website (`open-neuromorphic.github.io`), bots (`ops-bots`), and partner outreach (`partner_pipeline`).",
        "Audit whether recent proposals align with ONM's Organisational Charter, `open-definition.md` permissive license policy, and Sponsorship Policy v1.0.",
    ],
    "volunteer-onboarding": [
        "Create a clear Day-1 contributor briefing tailored to this track: current goals, where active work lives, what is already shipped, and the 3 highest-value beginner-friendly tasks I can pick up this week.",
        "Summarize recent contributor discussions and open issues in plain language, linking each item to its exact `<channel id=\"...\">` or `gh:<repo>:issue:<n>` citation.",
        "Explain ONM's open-license rules (`open-definition.md`) and contribution etiquette relevant to this initiative, flagging anything requiring Core Leadership Team review.",
    ],
    "partner-brief": [
        "Build a concise pre-call briefing covering prior history with this partner/track, alignment with ONM's `open-definition.md` and Sponsorship Policy, open mutual commitments, and 3 concrete collaboration proposals.",
        "List exact questions to clarify on the next call (licensing, attribution, platform boundaries, deliverables, timeline) without over-promising ONM resources.",
        "Draft a follow-up summary email skeleton grounded strictly in facts present in this bundle.",
    ],
    "general": [
        "Summarize the most important recent updates, ratified decisions, and active blockers in this bundle with exact source citations.",
        "Identify open GitHub issues/PRs approaching or exceeding the 72h operational / 7d policy lazy-consensus windows.",
        "Highlight any gaps, stale records, or unverified assumptions that warrant human follow-up.",
    ],
}


def _build_system_directive_xml(max_tier: str, intent: str, shareable: bool) -> str:
    prompts = _INTENT_STARTER_PROMPTS.get(intent, _INTENT_STARTER_PROMPTS["general"])
    share_line = (
        "SHAREABLE EXPORT: Personal emails and internal operator notes have been stripped/redacted for peer sharing."
        if (shareable or max_tier != "ec")
        else "INTERNAL OPS BUNDLE: Restricted to Core Leadership Team / local operator analysis. Do not redistribute externally without regenerating with --shareable."
    )
    lines = [
        f"ONM CONTEXT BUNDLE BRIEFING (tier={max_tier}, intent={intent}, shareable={str(shareable).lower()})",
        share_line,
        "",
        "GOVERNANCE & POLICY INVARIANTS:",
        "- Charter terminology: Always use 'Core Leadership Team', 'Core Leadership Election', and 'Voting Members' (never legacy 'EC' / 'Executive Committee' or ambiguous bare 'members').",
        "- Open-license policy (communications policies/open-definition.md, or docs/policies/open-definition.md): Permissive/reciprocal open licenses qualify (CC BY, CC BY-SA, CC0, MIT, Apache 2.0, BSD); exclude NC, ND, and default arXiv non-exclusive licenses from open feeds.",
        "- Sponsorship & neutrality: Sponsors have zero editorial control; external consortia cannot claim ONM endorsement or metrics without explicit written agreement.",
        "- Attribution: Never infer institutional ownership for individual-maintained software unless explicitly declared by the project.",
        "",
        "GROUNDING & CITATION RULES:",
        "- Separate ratified decisions from proposals, opinions, or brainstorming.",
        "- Cite sources explicitly using `<transcript source_id=\"...\" title=\"...\">`, `<channel id=\"...\">`, and `gh:<repo>:(pr|issue):<number>`.",
        "- Never invent owners, dates, URLs, DOIs, or commitments not supported by this bundle.",
        "",
        "QUICK-START PROMPTS:",
    ]
    for i, p in enumerate(prompts, start=1):
        lines.append(f"{i}. {p}")
    body = "\n".join(lines)
    return (
        f'<system_directive intent="{escape_xml(intent)}" tier="{escape_xml(max_tier)}" '
        f'shareable="{str(shareable).lower()}">\n{cdata_wrap(body)}\n</system_directive>'
    )


def _compute_age_and_sla(created_at: str | None, now_utc: datetime) -> tuple[int | None, str | None]:
    if not created_at:
        return None, None
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = max(0, (now_utc - dt).days)
        if age_days >= 7:
            return age_days, "overdue_7d"
        if age_days >= 3:
            return age_days, "overdue_72h"
        return age_days, "within_sla"
    except Exception:
        return None, None


async def _build_active_governance_map(max_tier: str = "ec") -> str:
    max_rank = max_tier_rank(max_tier)
    targets: list[tuple[str, str]] = []
    if config.GITHUB_REPOS:
        for r in config.GITHUB_REPOS:
            if TIER_RANKS.get(getattr(r, "audience_tier", "ec"), TIER_RANKS["ec"]) <= max_rank:
                pair = (r.owner, r.repo)
                if pair not in targets:
                    targets.append(pair)
        if not targets:
            return ""
    else:
        targets.append((config.PROD_REPO_OWNER, "communications"))

    now_utc = datetime.now(timezone.utc)
    prs: list[str] = []
    issues: list[str] = []
    errors: list[str] = []

    for owner, repo in targets:
        try:
            open_items = await search_issues(f"repo:{owner}/{repo} is:open")
            for item in open_items:
                author_raw = item.user.login if item.user else "ghost"
                author_resolved = resolve_github_author(author_raw)
                title = escape_xml(item.title)
                repo_esc = escape_xml(repo)
                age_days, sla = _compute_age_and_sla(getattr(item, "created_at", None), now_utc)
                extra_attrs = f' repo="{repo_esc}"'
                if age_days is not None and sla is not None:
                    extra_attrs += f' age_days="{age_days}" sla_status="{sla}"'

                if item.pull_request:
                    prs.append(
                        f'    <pull_request id="gh:{repo_esc}:pr:{item.number}"{extra_attrs}>\n'
                        f'      <title>{title}</title>\n'
                        f'      <author>{escape_xml(author_resolved)}</author>\n'
                        f'    </pull_request>'
                    )
                else:
                    issues.append(
                        f'    <issue id="gh:{repo_esc}:issue:{item.number}"{extra_attrs}>\n'
                        f'      <title>{title}</title>\n'
                        f'      <author>{escape_xml(author_resolved)}</author>\n'
                        f'    </issue>'
                    )
        except Exception as e:
            errors.append(f"  <!-- Error fetching state map for {owner}/{repo}: {e} -->")

    xml = ["<active_governance_state_map>"]
    xml.extend(errors)
    xml.append("  <open_pull_requests>")
    xml.extend(prs)
    xml.append("  </open_pull_requests>")
    xml.append("  <open_issues>")
    xml.extend(issues)
    xml.append("  </open_issues>")
    xml.append("</active_governance_state_map>")
    return "\n".join(xml)


def _build_agenda_briefing_xml(lib: ContextLibrary, max_tier: str) -> str:
    max_rank = max_tier_rank(max_tier)
    allowed = [
        e for e in lib.entries.values()
        if not e.excluded and TIER_RANKS.get(e.audience_tier, TIER_RANKS["ec"]) <= max_rank
    ]
    meetings = [
        e for e in allowed
        if e.source_type in ("ec_transcript", "meeting_transcript")
    ]
    meetings.sort(key=lambda e: (e.date, e.id), reverse=True)

    tier = normalize_audience_tier(max_tier)
    if tier == "ec":
        anchor_candidates = [e for e in meetings if e.source_type == "ec_transcript"]
    elif tier == "onr_dev":
        anchor_candidates = [e for e in meetings if e.category_tag == "onr-meeting"]
    else:
        anchor_candidates = meetings
    anchor_date = anchor_candidates[0].date if anchor_candidates else None

    xml = ["<agenda_briefing>"]
    if anchor_date:
        delta_items = [e for e in allowed if e.date >= anchor_date]
        delta_items.sort(key=lambda e: (e.date, e.id), reverse=True)
        xml.append(f'  <since_last_meeting anchor_date="{escape_xml(anchor_date)}" count="{len(delta_items)}">')
        for e in delta_items[:30]:
            xml.append(
                f'    <item id="{escape_xml(e.id)}" date="{escape_xml(e.date)}" '
                f'type="{escape_xml(e.source_type)}" category="{escape_xml(e.category_tag)}" '
                f'title="{escape_xml(e.title)}" />'
            )
        xml.append("  </since_last_meeting>")
    else:
        xml.append('  <since_last_meeting anchor_date="" count="0" />')

    recent_meetings = meetings[:15]
    xml.append(f'  <recent_meetings_index count="{len(recent_meetings)}">')
    for m in recent_meetings:
        xml.append(
            f'    <meeting source_id="{escape_xml(m.id)}" date="{escape_xml(m.date)}" '
            f'category="{escape_xml(m.category_tag)}" title="{escape_xml(m.title)}" />'
        )
    xml.append("  </recent_meetings_index>")
    xml.append("</agenda_briefing>")
    return "\n".join(xml)


_NON_EC_STRIP_GLOSSARY_FIELDS = (
    "notes",
    "email",
    "emails",
    "phone",
    "discord_id",
    "fathom_names",
    "transcript_aliases",
)


def _get_entity_glossary_xml(max_tier: str = "ec", shareable: bool = False) -> str:
    path = Path(config.META_DIR) / "entity_glossary.json"
    if not path.exists():
        return "<entity_glossary />"

    strip_sensitive = (max_tier != "ec") or shareable
    raw = path.read_text(encoding="utf-8")
    raw = re.sub(r",\s*([\]}])", r"\1", raw)
    try:
        parsed = json.loads(raw)
        sanitized = {}
        for k, v in parsed.items():
            if k == "known_non_persons" or not isinstance(v, dict):
                sanitized[k] = v
                continue
            entry_copy = dict(v)
            entry_copy.pop("verification_token", None)
            entry_copy.pop("verification_status", None)
            entry_copy.pop("pending_social_links", None)
            if strip_sensitive:
                for field in _NON_EC_STRIP_GLOSSARY_FIELDS:
                    entry_copy.pop(field, None)
            sanitized[k] = entry_copy
        safe_json = json.dumps(sanitized, indent=2).replace("]]>", "]]&gt;")
        return f"<entity_glossary>\n<![CDATA[\n{safe_json}\n]]>\n</entity_glossary>"
    except json.JSONDecodeError:
        if strip_sensitive:
            return "<entity_glossary />"
        return f"<entity_glossary>\n<![CDATA[\n{raw.replace(']]>', ']]&gt;')}\n]]>\n</entity_glossary>"


def _get_cross_plane_state_xml() -> str:
    path = Path(config.META_DIR) / "cross_plane_state.json"
    if not path.exists():
        return ""
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return ""
    safe_raw = raw.replace("]]>", "]]&gt;")
    return f"<cross_plane_state>\n<![CDATA[\n{safe_raw}\n]]>\n</cross_plane_state>"


def _get_partner_pipeline_xml(max_tier: str = "ec") -> str:
    allowed_rank = TIER_RANKS.get("onr_dev", 2)
    if TIER_RANKS.get(max_tier, 0) < allowed_rank:
        return ""
    path = Path(config.META_DIR) / "partner_pipeline.json"
    if not path.exists():
        return ""
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return ""
    safe_raw = raw.replace("]]>", "]]&gt;")
    return f"<partner_pipeline>\n<![CDATA[\n{safe_raw}\n]]>\n</partner_pipeline>"


def _get_threads_ledger_xml(max_tier: str = "ec") -> str:
    if max_tier != "ec":
        return ""
    path = Path(config.META_DIR) / "threads_ledger.json"
    if not path.exists():
        return ""
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return ""
    safe_raw = raw.replace("]]>", "]]&gt;")
    return f"<threads_ledger>\n<![CDATA[\n{safe_raw}\n]]>\n</threads_ledger>"


def _get_gdrive_index_xml(max_tier: str = "ec") -> str:
    if max_tier != "ec":
        return ""
    path = Path(config.META_DIR) / "gdrive_index.json"
    if not path.exists():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        compact = {
            "indexed_at": data.get("indexed_at"),
            "account": data.get("account"),
            "root_item_count": data.get("root_item_count"),
            "key_assets": data.get("key_assets") or {},
        }
        safe_raw = json.dumps(compact, indent=2).replace("]]>", "]]&gt;")
        return f"<gdrive_index>\n<![CDATA[\n{safe_raw}\n]]>\n</gdrive_index>"
    except Exception:
        return ""


def _prune_old_bundles(out_dir: Path, max_tier: str, keep: int = 5, ext: str = "xml") -> int:
    if not out_dir.exists() or keep < 1:
        return 0
    pattern = f"onm_context_{max_tier}_*.{ext}"
    matches = sorted(out_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for stale in matches[keep:]:
        try:
            stale.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _read_and_redact_discord(
    lib: ContextLibrary,
    keys: list[str],
    since: str | None,
    profile: str,
    max_tier: str,
    redact_emails: bool | None = None,
) -> tuple[str, int]:
    content, doc_count = fetch_discord_history(lib, keys, since, profile, max_tier=max_tier)
    if not content.strip():
        return "", 0
    do_redact = (max_tier != "ec") if redact_emails is None else redact_emails
    safe_content, _ = scan_and_redact(content, redact_emails=do_redact)
    return safe_content, doc_count


def _read_and_redact_transcripts(
    lib: ContextLibrary,
    tags: str,
    since: str | None,
    profile: str,
    max_tier: str,
    redact_emails: bool | None = None,
) -> tuple[str, int]:
    content, count = fetch_transcripts(lib, tags=tags, since=since, profile=profile, max_tier=max_tier)
    if not content.strip():
        return "", 0
    do_redact = (max_tier != "ec") if redact_emails is None else redact_emails
    safe_content, _ = scan_and_redact(content, redact_emails=do_redact)
    return safe_content, count


def _write_bundle_and_prune(out_dir: Path, max_tier: str, final_str: str, ext: str = "xml", ts: str | None = None) -> tuple[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = ts or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_path = out_dir / f"onm_context_{max_tier}_{stamp}.{ext}"
    atomic_write_text(out_path, final_str)
    size_bytes = out_path.stat().st_size
    _prune_old_bundles(out_dir, max_tier=max_tier, keep=5, ext=ext)
    return str(out_path), size_bytes


def render_markdown_bundle(xml_str: str) -> str:
    """Renders a compiled ONM XML context bundle into clean, portable Markdown (NotebookLM/AI Studio friendly)."""
    root = ET.fromstring(xml_str)
    ts = root.attrib.get("timestamp", "")
    lines: list[str] = [f"# ONM Context Bundle ({ts})" if ts else "# ONM Context Bundle", ""]

    meta = root.find("metadata")
    meta_kv: list[str] = []
    if meta is not None:
        for child in meta:
            if len(child):
                for sub in child:
                    val = (sub.text or "").strip()
                    if val:
                        meta_kv.append(f"- **{sub.tag}:** `{val}`")
            else:
                val = (child.text or "").strip()
                if val:
                    meta_kv.append(f"- **{child.tag}:** `{val}`")

    directive = root.find("system_directive")
    if directive is not None:
        lines += [
            "## System Directive & Starter Prompts",
            "",
            (directive.text or "").strip(),
            "",
        ]

    if meta_kv:
        lines += ["## Metadata", "", *meta_kv, ""]

    agenda = root.find("agenda_briefing")
    if agenda is not None:
        lines += ["## Agenda Briefing & Recent Meetings", ""]
        delta = agenda.find("since_last_meeting")
        if delta is not None:
            anchor = delta.attrib.get("anchor_date", "")
            items = list(delta.findall("item"))
            header = f"### Activity Since Last Meeting (`{anchor}`)" if anchor else "### Activity Since Last Meeting"
            lines.append(header)
            if items:
                for it in items:
                    lines.append(
                        f"- `{it.attrib.get('date', '')}` **{it.attrib.get('title', '')}** "
                        f"(`{it.attrib.get('id', '')}` | {it.attrib.get('type', '')}/{it.attrib.get('category', '')})"
                    )
            else:
                lines.append("- (No newer indexed items.)")
            lines.append("")
        recent = agenda.find("recent_meetings_index")
        if recent is not None:
            meetings = list(recent.findall("meeting"))
            if meetings:
                lines.append("### Recent Meetings Index")
                for m in meetings:
                    lines.append(
                        f"- `{m.attrib.get('date', '')}` **{m.attrib.get('title', '')}** "
                        f"(`{m.attrib.get('source_id', '')}` | `{m.attrib.get('category', '')}`)"
                    )
                lines.append("")

    gov_map = root.find("active_governance_state_map")
    if gov_map is not None:
        lines += ["## Active GitHub PRs & Issues", ""]
        for container_tag, label in (("open_pull_requests", "Open Pull Requests"), ("open_issues", "Open Issues")):
            container = gov_map.find(container_tag)
            items = list(container) if container is not None else []
            lines.append(f"### {label} ({len(items)})")
            if items:
                for it in items:
                    t = (it.findtext("title") or "").strip()
                    a = (it.findtext("author") or "").strip()
                    item_id = it.attrib.get("id", "")
                    age = it.attrib.get("age_days")
                    sla = it.attrib.get("sla_status")
                    sla_txt = f" | {age}d ({sla})" if age is not None and sla else ""
                    lines.append(f"- `{item_id}` **{t}** — {a}{sla_txt}")
            else:
                lines.append("- (None)")
            lines.append("")

    cp_node = root.find("cross_plane_state")
    if cp_node is not None and (cp_node.text or "").strip():
        lines += ["## Cross-Plane State", "", "```json", (cp_node.text or "").strip(), "```", ""]

    ledger_sections = [
        ("partner_pipeline", "Partner Pipeline"),
        ("threads_ledger", "Active Strategic Threads (`threads_ledger`)"),
        ("gdrive_index", "Google Drive Key Assets (`gdrive_index`)"),
    ]
    present_ledgers = [(tag, lbl, root.find(tag)) for tag, lbl in ledger_sections if root.find(tag) is not None]
    if present_ledgers:
        lines += ["## Strategic Ledgers", ""]
        for _, lbl, node in present_ledgers:
            lines += [f"### {lbl}", "", "```json", (node.text or "").strip(), "```", ""]

    glossary = root.find("entity_glossary")
    if glossary is not None and (glossary.text or "").strip():
        lines += ["## Entity Glossary", "", "```json", (glossary.text or "").strip(), "```", ""]

    op_data = root.find("operational_data")
    if op_data is not None:
        lines += ["## Operational Data", ""]
        transcripts_node = op_data.find("meeting_transcripts")
        if transcripts_node is not None:
            for tr in transcripts_node.findall("transcript"):
                title = tr.attrib.get("title") or tr.attrib.get("id", "Meeting")
                date = tr.attrib.get("date", "")
                src_id = tr.attrib.get("source_id") or tr.attrib.get("id", "")
                pv = tr.attrib.get("prompt_version", "")
                pv_txt = f" | {pv}" if pv else ""
                lines.append(f"### Meeting: {title} (`{date}` | `{src_id}`{pv_txt})")
                lines.append("")
                body_node = tr.find("summary")
                if body_node is None:
                    body_node = tr.find("raw_transcript")
                if body_node is not None and (body_node.text or "").strip():
                    lines.append((body_node.text or "").strip())
                    lines.append("")

        discord_node = op_data.find("discord_channels")
        if discord_node is not None:
            for ch in discord_node.findall("channel"):
                cid = ch.attrib.get("id", "channel")
                lines.append(f"### Discord: `{cid}`")
                lines.append("")
                body_node = ch.find("summary")
                if body_node is None:
                    body_node = ch.find("raw_log")
                if body_node is not None and (body_node.text or "").strip():
                    lines.append((body_node.text or "").strip())
                    lines.append("")

        for repo in op_data.findall("repository"):
            rid = repo.attrib.get("id", "repository")
            lines += [f"### Repository: `{rid}`", ""]
            docs = repo.find("documents")
            if docs is not None:
                for doc_node in docs.findall("document"):
                    dpath = doc_node.attrib.get("path", "doc")
                    lines += [f"#### `{dpath}`", "", (doc_node.text or "").strip(), ""]
            activity = repo.find("github_activity")
            if activity is not None and (activity.text or "").strip():
                lines += [f"#### Activity", "", (activity.text or "").strip(), ""]

    return "\n".join(lines).rstrip() + "\n"


async def build_bundle(
    args: ContextBuildRequest,
    caller_name: str,
    lib: ContextLibrary,
    progress_cb: Callable[[int, str], Awaitable[None]] = None,
):
    now_utc = datetime.now(timezone.utc)
    timestamp = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_file = now_utc.strftime("%Y%m%d_%H%M%S")
    max_tier = args.max_tier
    shareable = bool(getattr(args, "shareable", False))
    intent = getattr(args, "intent", "general") or "general"
    output_format = getattr(args, "output_format", "xml") or "xml"
    redact_pii = (max_tier != "ec") or shareable

    since_dt = parse_since_utc(args.since, now=now_utc)
    since_date_str = since_dt.strftime("%Y-%m-%d") if since_dt else None
    lookback_days = max(1, (now_utc - since_dt).days) if since_dt else 30

    doc = [f'<onm_context_bundle timestamp="{timestamp}">']

    doc.append("<metadata>")
    doc.append(f"  <profile>{escape_xml(args.profile)}</profile>")
    doc.append(f"  <max_tier>{escape_xml(max_tier)}</max_tier>")
    doc.append(f"  <intent>{escape_xml(intent)}</intent>")
    doc.append(f"  <shareable>{str(shareable).lower()}</shareable>")
    doc.append("  <parameters>")
    doc.append(f"    <since>{escape_xml(since_date_str or 'None')}</since>")
    doc.append(f"    <lookback_window_days>{lookback_days}</lookback_window_days>")
    doc.append("  </parameters>")

    stats = []
    content_chunks = []
    step_idx = 0

    if args.discord:
        if progress_cb:
            await progress_cb(step_idx, "🟦")
        keys = [k.strip() for k in args.discord.split(",") if k.strip()] if args.discord != "all" else ["all"]
        safe_content, doc_count = await asyncio.to_thread(
            _read_and_redact_discord, lib, keys, since_date_str, args.profile, max_tier, redact_pii
        )
        if safe_content:
            content_chunks.append(f"<discord_channels>\n{safe_content}\n</discord_channels>")
            stats.append(f"    <discord_months>{doc_count}</discord_months>")
        if progress_cb:
            await progress_cb(step_idx, "🟩")
        step_idx += 1

    if args.transcripts:
        if progress_cb:
            await progress_cb(step_idx, "🟦")
        safe_content, count = await asyncio.to_thread(
            _read_and_redact_transcripts, lib, args.transcripts, since_date_str, args.profile, max_tier, redact_pii
        )
        if safe_content:
            content_chunks.append(f"<meeting_transcripts>\n{safe_content}\n</meeting_transcripts>")
            stats.append(f"    <transcripts>{count}</transcripts>")
        if progress_cb:
            await progress_cb(step_idx, "🟩")
        step_idx += 1

    if args.github:
        if progress_cb:
            await progress_cb(step_idx, "🟦")
        gh_mode = args.github_mode
        gh_content, count = await fetch_github_content(
            args.github, mode=gh_mode, since_dt=since_dt, max_tier=max_tier
        )
        if gh_content.strip():
            safe_content, _ = await asyncio.to_thread(scan_and_redact, gh_content, redact_pii)
            content_chunks.append(safe_content)
            stats.append(f"    <github_repos>{count}</github_repos>")
        if progress_cb:
            await progress_cb(step_idx, "🟩")
        step_idx += 1

    if progress_cb:
        await progress_cb(step_idx, "🟦")

    doc.append("  <statistics>")
    doc.extend(stats)
    doc.append("  </statistics>")
    doc.append("</metadata>\n")

    doc.append(_build_system_directive_xml(max_tier=max_tier, intent=intent, shareable=shareable) + "\n")

    glossary_xml = await asyncio.to_thread(_get_entity_glossary_xml, max_tier, shareable)
    doc.append(glossary_xml + "\n")

    state_map = await _build_active_governance_map(max_tier=max_tier)
    if state_map:
        doc.append(state_map + "\n")

    cross_plane_xml = await asyncio.to_thread(_get_cross_plane_state_xml)
    if cross_plane_xml:
        doc.append(cross_plane_xml + "\n")

    partner_xml = await asyncio.to_thread(_get_partner_pipeline_xml, max_tier)
    if partner_xml:
        doc.append(partner_xml + "\n")

    threads_xml = await asyncio.to_thread(_get_threads_ledger_xml, max_tier)
    if threads_xml:
        doc.append(threads_xml + "\n")

    gdrive_xml = await asyncio.to_thread(_get_gdrive_index_xml, max_tier)
    if gdrive_xml:
        doc.append(gdrive_xml + "\n")

    agenda_xml = await asyncio.to_thread(_build_agenda_briefing_xml, lib, max_tier)
    if agenda_xml:
        doc.append(agenda_xml + "\n")

    doc.append("<operational_data>\n")
    doc.extend(content_chunks)
    doc.append("</operational_data>\n")

    doc.append("</onm_context_bundle>")

    final_xml = "\n".join(doc).replace("\r\n", "\n")
    out_dir = Path(config.ARTIFACTS_DIR) / "bundles"

    if output_format == "md":
        md_str = await asyncio.to_thread(render_markdown_bundle, final_xml)
        md_path, md_bytes = await asyncio.to_thread(_write_bundle_and_prune, out_dir, max_tier, md_str, "md", ts_file)
        if progress_cb:
            await progress_cb(step_idx, "🟩")
        return md_str, md_path, md_bytes

    out_filepath, size_bytes = await asyncio.to_thread(_write_bundle_and_prune, out_dir, max_tier, final_xml, "xml", ts_file)
    if output_format == "both":
        md_str = await asyncio.to_thread(render_markdown_bundle, final_xml)
        await asyncio.to_thread(_write_bundle_and_prune, out_dir, max_tier, md_str, "md", ts_file)

    if progress_cb:
        await progress_cb(step_idx, "🟩")
    return final_xml, out_filepath, size_bytes


async def get_or_create_global_bundle(lib: ContextLibrary, force_rebuild: bool = False) -> str:
    cache_path = cache_get("latest_compact_bundle.xml", subdir="bundles")

    if cache_path and not force_rebuild and not is_expired(cache_path, 12 * 3600):
        return await asyncio.to_thread(cache_path.read_text, encoding="utf-8")

    req = ContextBuildRequest(
        profile="compact",
        discord="all",
        transcripts="all",
        github="all",
        github_mode="docs",
        since=None,
        max_tier="ec",
        dry_run=False,
        out=None
    )

    content, _, _ = await build_bundle(req, caller_name="System Cache (Auto-Rebuild)", lib=lib)
    await asyncio.to_thread(cache_put, "latest_compact_bundle.xml", content, "bundles")
    return content
