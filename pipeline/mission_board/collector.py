from __future__ import annotations

import asyncio
import logging
import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import config
from models.social import (
    MissionBoardIssueItem,
    MissionBoardPriorityTier,
    MissionBoardWindow,
    WeeklyMissionBoardExport,
)
from services.http import get_session

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_WEBSITE_CHECKOUT = Path("/home/iguana/Projects/WebstormProjects/open-neuromorphic.github.io")
PUBLIC_SITE_BASE = "https://open-neuromorphic.org"

GFI_ALIASES = frozenset({
    "good first issue",
    "good-first-issue",
    "first-timers-only",
    "beginner",
    "beginner-friendly",
    "starter",
    "easy",
    "low-hanging-fruit",
})

HW_ALIASES = frozenset({
    "help wanted",
    "help-wanted",
    "contributions welcome",
    "contribution welcome",
    "pr welcome",
    "prs welcome",
    "up-for-grabs",
    "community",
})

ACTIONABLE_TAGS = frozenset({
    "enhancement",
    "bug",
    "documentation",
    "docs",
    "testing",
    "test",
    "feature",
    "performance",
    "interoperability",
    "refactor",
    "ci",
})

EXCLUDED_LABELS = frozenset({
    "wontfix",
    "invalid",
    "duplicate",
    "question",
    "announcement",
    "security",
    "security advisory",
    "stale",
    "blocked",
    "in progress",
    "wip",
    "on hold",
    "meta",
    "pinned",
})

EXCLUDED_TITLE_RE = re.compile(
    r"\b(security incident|cve-\d+|malicious|phishing|spam)\b",
    re.IGNORECASE,
)

_GITHUB_REPO_RE = re.compile(r"https?://(?:www\.)?github\.com/([^/'\"\s#?]+)/([^/'\"\s#?]+)", re.IGNORECASE)
_YAML_FM_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_TOML_FM_RE = re.compile(r"\A\+\+\+\s*\n(.*?)\n\+\+\+\s*(?:\n|\Z)", re.DOTALL)
_CODE_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_BOILERPLATE_HEADING_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\*\*)?"
    r"(?:describe the bug|bug description|description|summary|context|background|"
    r"problem statement|is your feature request related to a problem\??|"
    r"describe the solution you'?d like|expected behavior|to reproduce|additional context)"
    r"(?:\*\*)?\s*:?\s*$",
    re.IGNORECASE,
)
_CHECKBOX_RE = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s*")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|#{1,6})\s+")
_INLINE_CODE_RE = re.compile(r"`+([^`]+)`+")
_WS_RE = re.compile(r"\s+")

_FALLBACK_PROJECTS: tuple[dict[str, Any], ...] = (
    {"name": "AEStream", "slug": "aestream", "repo": "aestream/aestream", "description": "High-performance streaming library for event-based data.", "is_collab_network": True, "is_mission_board": False},
    {"name": "BindsNET", "slug": "bindsnet", "repo": "bindsnet/bindsnet", "description": "PyTorch-based framework for simulating spiking neural networks.", "is_collab_network": True, "is_mission_board": True},
    {"name": "Brian", "slug": "brian", "repo": "brian-team/brian2", "description": "Flexible equation-based simulator for spiking neural networks.", "is_collab_network": True, "is_mission_board": True},
    {"name": "Faery", "slug": "faery", "repo": "aestream/faery", "description": "High-performance library for processing event-based camera data.", "is_collab_network": True, "is_mission_board": True},
    {"name": "GeNN", "slug": "genn", "repo": "genn-team/genn", "description": "GPU-accelerated simulator for large-scale spiking neural networks.", "is_collab_network": True, "is_mission_board": True},
    {"name": "mlGeNN", "slug": "ml_genn", "repo": "genn-team/ml_genn", "description": "Spike-based machine learning framework built on GeNN.", "is_collab_network": False, "is_mission_board": True},
    {"name": "NIR", "slug": "neuromorphic-intermediate-representation", "repo": "neuromorphs/NIR", "description": "Community-driven Neuromorphic Intermediate Representation standard.", "is_collab_network": True, "is_mission_board": True},
    {"name": "NIRTorch", "slug": "nirtorch", "repo": "neuromorphs/NIRTorch", "description": "PyTorch integration for the Neuromorphic Intermediate Representation.", "is_collab_network": True, "is_mission_board": True},
    {"name": "Norse", "slug": "norse", "repo": "norse/norse", "description": "Deep learning with spiking neural networks in PyTorch.", "is_collab_network": False, "is_mission_board": True},
    {"name": "ONM Website", "slug": None, "repo": "open-neuromorphic/open-neuromorphic.github.io", "description": "The Open Neuromorphic community website and resource hub.", "is_collab_network": False, "is_mission_board": True},
    {"name": "snnTorch", "slug": "snntorch", "repo": "jeshraghian/snntorch", "description": "Gradient-based training of spiking neural networks in PyTorch.", "is_collab_network": True, "is_mission_board": True},
    {"name": "Tonic", "slug": "tonic", "repo": "neuromorphs/tonic", "description": "Event-based datasets and transformations for neuromorphic vision.", "is_collab_network": False, "is_mission_board": True},
    {"name": "Neuromorphic Drivers", "slug": "neuromorphic-drivers", "repo": "neuromorphicsystems/neuromorphic-drivers", "description": "Cross-platform event-based camera drivers.", "is_collab_network": True, "is_mission_board": True},
)


def _derive_family(repo: str) -> str:
    low = repo.lower()
    if low.startswith("neuromorphs/nir"):
        return "nir"
    if low.startswith("genn-team/"):
        return "genn"
    return low


def _extract_github_repo(url_str: str | None) -> str | None:
    if not url_str:
        return None
    m = _GITHUB_REPO_RE.search(str(url_str).strip())
    if not m:
        return None
    owner = m.group(1).strip()
    repo = m.group(2).strip().rstrip("/").removesuffix(".git")
    if not owner or not repo:
        return None
    return f"{owner}/{repo}"


def _parse_frontmatter(text: str) -> dict[str, Any]:
    clean = text.lstrip("\ufeff")
    m_toml = _TOML_FM_RE.match(clean)
    if m_toml:
        try:
            data = tomllib.loads(m_toml.group(1))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    m_yaml = _YAML_FM_RE.match(clean)
    if not m_yaml:
        return {}
    result: dict[str, Any] = {}
    lines = m_yaml.group(1).splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            i += 1
            continue
        if line[0].isspace():
            i += 1
            continue
        key, raw_val = line.split(":", 1)
        val = raw_val.strip()
        if val in (">", ">-", ">+", "|", "|-", "|+"):
            block_lines: list[str] = []
            i += 1
            while i < len(lines):
                nxt = lines[i]
                if nxt.strip() == "" or nxt[0].isspace():
                    if nxt.strip():
                        block_lines.append(nxt.strip())
                    i += 1
                else:
                    break
            result[key.strip()] = " ".join(block_lines).strip()
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif val.lower() == "true":
            val = True
        elif val.lower() == "false":
            val = False
        result[key.strip()] = val
        i += 1
    return result


def _resolve_website_dir(website_dir: Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if website_dir is not None:
        candidates.append(Path(website_dir))
    if getattr(config, "MISSION_BOARD_WEBSITE_DIR", None):
        candidates.append(Path(str(config.MISSION_BOARD_WEBSITE_DIR)).expanduser())
    candidates.append(DEFAULT_WEBSITE_CHECKOUT)
    candidates.append(
        Path(config.GITHUB_DATA_DIR) / "repos" / f"{config.PROD_REPO_OWNER}_{config.PROD_REPO_NAME}"
    )

    for cand in candidates:
        if cand.is_dir() and (
            (cand / "data" / "community_projects.toml").is_file()
            or (cand / "data" / "supporters.toml").is_file()
        ):
            return cand
    return None


def _load_software_index(website_dir: Path) -> dict[str, dict[str, str]]:
    sw_root = website_dir / "content" / "neuromorphic-computing" / "software"
    if not sw_root.is_dir():
        return {}
    index: dict[str, dict[str, str]] = {}
    for md_path in sorted(sw_root.rglob("index.md")):
        if md_path.name != "index.md":
            continue
        try:
            fm = _parse_frontmatter(md_path.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
        if fm.get("draft") is True:
            continue
        slug = md_path.parent.name
        repo = _extract_github_repo(fm.get("source_code"))
        rel_dir = md_path.parent.relative_to(website_dir / "content").as_posix()
        project_url = f"{PUBLIC_SITE_BASE}/{rel_dir}/"
        index[slug] = {
            "slug": slug,
            "title": str(fm.get("title") or slug).strip(),
            "description": str(fm.get("description") or "").strip(),
            "repo": repo or "",
            "project_url": project_url,
        }
    return index


def load_mission_board_projects(website_dir: Path | None = None) -> list[dict[str, Any]]:
    """Loads the deduplicated union of Mission Board and Collaboration Network GitHub repos."""
    resolved = _resolve_website_dir(website_dir)
    if resolved is None:
        logger.warning("No website checkout found; using built-in Mission Board project list.")
        return [
            {
                **p,
                "project_url": (
                    f"{PUBLIC_SITE_BASE}/neuromorphic-computing/software/"
                    if p.get("slug")
                    else config.MISSION_BOARD_URL
                ),
                "family": _derive_family(p["repo"]),
            }
            for p in _FALLBACK_PROJECTS
        ]

    sw_index = _load_software_index(resolved)
    community_data: dict[str, Any] = {}
    supporters_data: dict[str, Any] = {}

    cp_path = resolved / "data" / "community_projects.toml"
    if cp_path.is_file():
        with cp_path.open("rb") as f:
            community_data = tomllib.load(f)

    sup_path = resolved / "data" / "supporters.toml"
    if sup_path.is_file():
        with sup_path.open("rb") as f:
            supporters_data = tomllib.load(f)

    collab_slugs: set[str] = set()
    collab_entries: list[dict[str, Any]] = []
    for entry in supporters_data.get("foundational") or []:
        if not isinstance(entry, dict):
            continue
        slug = str(entry.get("slug") or "").strip()
        if not slug and entry.get("page_path"):
            pp = str(entry["page_path"]).strip().strip("/")
            if pp:
                slug = pp.rsplit("/", 1)[-1].strip()
        if slug:
            collab_slugs.add(slug)
            collab_entries.append({"slug": slug, "name": str(entry.get("name") or "").strip()})
        hero = entry.get("hero_display")
        if isinstance(hero, dict):
            h_slug = str(hero.get("slug") or "").strip()
            if h_slug:
                collab_slugs.add(h_slug)
                collab_entries.append({"slug": h_slug, "name": str(hero.get("name") or "").strip()})

    by_repo: dict[str, dict[str, Any]] = {}

    def _register(
        *,
        name: str,
        slug: str | None,
        repo: str,
        description: str,
        project_url: str | None,
        is_mission_board: bool,
        is_collab_network: bool,
    ) -> None:
        key = repo.lower()
        existing = by_repo.get(key)
        if existing is not None:
            existing["is_mission_board"] = existing["is_mission_board"] or is_mission_board
            existing["is_collab_network"] = existing["is_collab_network"] or is_collab_network
            if not existing["name"] and name:
                existing["name"] = name
            if not existing["description"] and description:
                existing["description"] = description
            if not existing["slug"] and slug:
                existing["slug"] = slug
            if not existing["project_url"] and project_url:
                existing["project_url"] = project_url
            return
        by_repo[key] = {
            "name": name or repo.split("/")[-1],
            "slug": slug or None,
            "repo": repo,
            "description": description,
            "project_url": project_url,
            "is_mission_board": is_mission_board,
            "is_collab_network": is_collab_network,
            "family": _derive_family(repo),
        }

    for proj in community_data.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        slug = str(proj.get("slug") or "").strip()
        sw = sw_index.get(slug, {}) if slug else {}
        repo = str(proj.get("repo") or sw.get("repo") or "").strip()
        if not repo or "/" not in repo:
            continue
        name = str(proj.get("name") or sw.get("title") or "").strip()
        description = str(proj.get("description") or sw.get("description") or "").strip()
        project_url = sw.get("project_url") or config.MISSION_BOARD_URL
        _register(
            name=name,
            slug=slug or None,
            repo=repo,
            description=description,
            project_url=project_url,
            is_mission_board=True,
            is_collab_network=slug in collab_slugs,
        )

    for entry in collab_entries:
        slug = entry["slug"]
        sw = sw_index.get(slug)
        if not sw or not sw.get("repo"):
            continue
        _register(
            name=entry["name"] or sw.get("title") or slug,
            slug=slug,
            repo=sw["repo"],
            description=sw.get("description") or "",
            project_url=sw.get("project_url") or config.MISSION_BOARD_URL,
            is_mission_board=False,
            is_collab_network=True,
        )

    return list(by_repo.values())


def clean_issue_summary(body: str | None, fallback: str = "", max_chars: int = 280) -> str:
    """Strips Markdown/HTML/template boilerplate and trims cleanly to a readable summary."""
    raw = (body or "").strip()
    if raw:
        text = _CODE_FENCE_RE.sub(" ", raw)
        text = _HTML_COMMENT_RE.sub(" ", text)
        text = _MD_IMAGE_RE.sub(" ", text)
        text = _MD_LINK_RE.sub(r"\1", text)
        text = _HTML_TAG_RE.sub(" ", text)

        kept_lines: list[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if _BOILERPLATE_HEADING_RE.match(stripped):
                continue
            if stripped.startswith(">"):
                stripped = stripped.lstrip(">").strip()
                if not stripped:
                    continue
            stripped = _CHECKBOX_RE.sub("", stripped)
            stripped = _BULLET_PREFIX_RE.sub("", stripped)
            stripped = _INLINE_CODE_RE.sub(r"\1", stripped)
            stripped = stripped.replace("`", "").replace("**", "").replace("__", "").strip()
            if stripped in ("---", "***", "___", "N/A", "None", "..."):
                continue
            kept_lines.append(stripped)

        cleaned = _WS_RE.sub(" ", " ".join(kept_lines)).strip()
    else:
        cleaned = ""

    if len(cleaned) < 25:
        cleaned = _WS_RE.sub(" ", (fallback or "").strip())

    if len(cleaned) <= max_chars:
        return cleaned

    cut = cleaned[:max_chars]
    dot = cut.rfind(". ")
    min_cut = max(100, int(max_chars * 0.55))
    if dot > min_cut:
        return cut[: dot + 1]
    return cut.rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ONM-MissionBoard-Bot",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if config.GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {config.GITHUB_TOKEN}"
    return headers


@dataclass
class RepoIssuesBundle:
    project: dict[str, Any]
    repo_language: str | None = None
    repo_description: str = ""
    repo_pushed_at: str | None = None
    archived: bool = False
    issues: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


async def fetch_repo_issues_bundle(
    project: dict[str, Any],
    *,
    session=None,
    headers: dict[str, str] | None = None,
) -> RepoIssuesBundle:
    """Fetches repo metadata plus GFI, Help Wanted, and newest open issues (deduplicated)."""
    repo = project["repo"]
    sess = session or await get_session()
    hdrs = headers if headers is not None else _github_headers()
    bundle = RepoIssuesBundle(project=project)

    try:
        meta_url = f"{GITHUB_API_BASE}/repos/{repo}"
        async with sess.get(meta_url, headers=hdrs) as resp:
            if resp.status == 200:
                meta = await resp.json()
                bundle.repo_language = meta.get("language") or None
                bundle.repo_description = str(meta.get("description") or "").strip()
                bundle.repo_pushed_at = meta.get("pushed_at") or None
                bundle.archived = bool(meta.get("archived", False))
            elif resp.status in (403, 429):
                bundle.error = f"HTTP {resp.status} rate limited on repo metadata"
                logger.warning(f"Mission Board scan: {repo} returned HTTP {resp.status} on metadata.")
                return bundle
            elif resp.status == 404:
                bundle.error = "HTTP 404 repository not found"
                logger.warning(f"Mission Board scan: {repo} not found (404).")
                return bundle
            else:
                logger.debug(f"Mission Board scan: {repo} metadata returned HTTP {resp.status}.")
    except Exception as e:
        bundle.error = str(e)
        logger.warning(f"Mission Board scan: failed metadata for {repo}: {e}")
        return bundle

    if bundle.archived:
        logger.info(f"Mission Board scan: skipping archived repo {repo}.")
        return bundle

    queries = (
        {"state": "open", "labels": "good first issue", "sort": "created", "direction": "desc", "per_page": 10},
        {"state": "open", "labels": "help wanted", "sort": "created", "direction": "desc", "per_page": 10},
        {"state": "open", "sort": "created", "direction": "desc", "per_page": 15},
    )
    by_number: dict[int, dict[str, Any]] = {}
    issues_url = f"{GITHUB_API_BASE}/repos/{repo}/issues"

    for params in queries:
        try:
            async with sess.get(issues_url, headers=hdrs, params=params) as resp:
                if resp.status in (403, 429):
                    bundle.error = f"HTTP {resp.status} rate limited on issues"
                    logger.warning(f"Mission Board scan: {repo} rate limited (HTTP {resp.status}).")
                    break
                if resp.status != 200:
                    logger.debug(f"Mission Board scan: {repo} query {params} returned HTTP {resp.status}.")
                    continue
                batch = await resp.json()
                if not isinstance(batch, list):
                    continue
                for raw in batch:
                    if not isinstance(raw, dict):
                        continue
                    if "pull_request" in raw or raw.get("locked"):
                        continue
                    num = raw.get("number")
                    if isinstance(num, int) and num not in by_number:
                        by_number[num] = raw
        except Exception as e:
            bundle.error = str(e)
            logger.warning(f"Mission Board scan: failed issues query for {repo}: {e}")
            break

    bundle.issues = list(by_number.values())
    return bundle


def _classify_labels(raw_labels: list[str]) -> tuple[bool, bool, list[str], list[str]]:
    lower_set = {lbl.strip().lower() for lbl in raw_labels if lbl and lbl.strip()}
    has_gfi = bool(lower_set & GFI_ALIASES)
    has_hw = bool(lower_set & HW_ALIASES)
    actionable = sorted(lower_set & ACTIONABLE_TAGS)

    display_tags: list[str] = []
    if has_gfi:
        display_tags.append("good first issue")
    if has_hw:
        display_tags.append("help wanted")
    for tag in actionable:
        if len(display_tags) >= 3:
            break
        display_tags.append(tag)
    return has_gfi, has_hw, actionable, display_tags


def _priority_info(
    has_gfi: bool, has_hw: bool, age_days: float
) -> tuple[MissionBoardPriorityTier, str]:
    if has_gfi and has_hw:
        return "good_first_and_help_wanted", "Good First + Help"
    if has_gfi:
        return "good_first_issue", "Good First Issue"
    if has_hw:
        return "help_wanted", "Help Wanted"
    if age_days <= 7:
        return "new_issue", "Active This Week"
    if age_days <= 30:
        return "new_issue", "Recent Activity"
    return "community_open", "Open Issue"


def _evaluate_issue(
    raw: dict[str, Any],
    bundle: RepoIssuesBundle,
    *,
    now: datetime,
    new_issue_days: int,
    repo_recency_map: dict[str, int],
) -> tuple[MissionBoardIssueItem, str] | None:
    if "pull_request" in raw or raw.get("locked") or bundle.archived:
        return None
    title = str(raw.get("title") or "").strip()
    if not title or EXCLUDED_TITLE_RE.search(title):
        return None

    raw_labels = [
        str(lbl.get("name") or "").strip()
        for lbl in (raw.get("labels") or [])
        if isinstance(lbl, dict) and lbl.get("name")
    ]
    lower_labels = {lbl.lower() for lbl in raw_labels}
    if lower_labels & EXCLUDED_LABELS:
        return None

    created_dt = _parse_iso(raw.get("created_at"))
    updated_dt = _parse_iso(raw.get("updated_at")) or created_dt
    pushed_dt = _parse_iso(bundle.repo_pushed_at)
    if created_dt is None or updated_dt is None:
        return None

    age_days = max(0.0, (now - created_dt).total_seconds() / 86400.0)
    updated_days = max(0.0, (now - updated_dt).total_seconds() / 86400.0)
    is_new = age_days <= float(new_issue_days)

    has_gfi, has_hw, actionable, display_tags = _classify_labels(raw_labels)
    priority_tier, priority_badge = _priority_info(has_gfi, has_hw, age_days)

    proj = bundle.project
    repo = proj["repo"]
    number = int(raw["number"])
    item_id = f"{repo}#{number}"
    fallback_desc = proj.get("description") or bundle.repo_description
    raw_body = raw.get("body")
    cleaned_from_body = clean_issue_summary(raw_body, fallback="", max_chars=280)
    substantive_body = len(cleaned_from_body) >= 80
    summary = clean_issue_summary(raw_body, fallback=fallback_desc, max_chars=280)

    assignees = raw.get("assignees") or []
    assignee_count = len(assignees) if isinstance(assignees, list) else (1 if raw.get("assignee") else 0)
    comments_count = int(raw.get("comments") or 0)

    score = 0.0
    reasons: list[str] = []

    if has_gfi and has_hw:
        score += 44
        reasons.append("good first issue + help wanted")
    elif has_gfi:
        score += 36
        reasons.append("good first issue")
    elif has_hw:
        score += 34
        reasons.append("help wanted")

    if actionable:
        score += 8

    if age_days <= 7:
        score += 75
        reasons.append("created this week")
    elif age_days <= 14:
        score += 66
        reasons.append("new issue")
    elif age_days <= 30:
        score += 56
        reasons.append("opened this month")
    elif age_days <= 90:
        score += 32
    elif age_days <= 180:
        score += 14
    elif age_days <= 365:
        score -= 4
    elif age_days <= 730:
        score -= 18
    else:
        score -= 34

    if updated_days > 365:
        score -= 12

    if pushed_dt is not None:
        pushed_days = max(0.0, (now - pushed_dt).total_seconds() / 86400.0)
        if pushed_days > 730:
            score -= 15

    if assignee_count == 0:
        score += 10
        reasons.append("unassigned")
    else:
        score -= 35

    if substantive_body:
        score += 8

    if comments_count <= 5:
        score += 4
    elif comments_count > 15:
        score -= 8

    is_collab = bool(proj.get("is_collab_network", False))
    if is_collab:
        score += 10
        reasons.append("Collab Network")

    repo_editions_ago = repo_recency_map.get(repo.lower())
    if repo_editions_ago == 1:
        score -= 28
    elif repo_editions_ago == 2:
        score -= 14

    item = MissionBoardIssueItem(
        rank=0,
        item_id=item_id,
        project_name=str(proj.get("name") or repo.split("/")[-1]),
        project_slug=proj.get("slug") or None,
        project_description=str(fallback_desc or ""),
        project_url=proj.get("project_url") or None,
        repo=repo,
        repo_language=bundle.repo_language,
        is_collab_network=is_collab,
        is_mission_board=bool(proj.get("is_mission_board", True)),
        number=number,
        title=title,
        summary=summary,
        url=str(raw.get("html_url") or f"https://github.com/{repo}/issues/{number}"),
        labels=raw_labels,
        display_tags=display_tags,
        has_good_first_issue=has_gfi,
        has_help_wanted=has_hw,
        is_new=is_new,
        created_at=created_dt.isoformat(),
        updated_at=updated_dt.isoformat(),
        comments_count=comments_count,
        assignee_count=assignee_count,
        priority_tier=priority_tier,
        priority_badge=priority_badge,
        score=round(score, 2),
        selection_reason=", ".join(reasons[:3]) or "open community issue",
    )
    return item, str(proj.get("family") or _derive_family(repo))


def score_and_select_issues(
    bundles: list[RepoIssuesBundle],
    *,
    limit: int = 5,
    now: datetime | None = None,
    new_issue_days: int | None = None,
    hard_exclude_item_ids: set[str] | None = None,
    repo_recency_map: dict[str, int] | None = None,
) -> tuple[list[MissionBoardIssueItem], int]:
    """Scores candidate issues across repos and selects a diverse top-N list."""
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    fresh_days = int(config.MISSION_BOARD_NEW_ISSUE_DAYS if new_issue_days is None else new_issue_days)
    excluded = {x.lower() for x in (hard_exclude_item_ids or set())}
    recency = {k.lower(): v for k, v in (repo_recency_map or {}).items()}

    candidates: list[tuple[MissionBoardIssueItem, str]] = []
    seen_ids: set[str] = set()
    for bundle in bundles:
        for raw in bundle.issues:
            ev = _evaluate_issue(
                raw,
                bundle,
                now=ref,
                new_issue_days=fresh_days,
                repo_recency_map=recency,
            )
            if ev is None:
                continue
            item, family = ev
            id_key = item.item_id.lower()
            if id_key in seen_ids:
                continue
            seen_ids.add(id_key)
            candidates.append((item, family))

    def _sort_key(pair: tuple[MissionBoardIssueItem, str]):
        item = pair[0]
        return (-item.score, 0 if item.is_collab_network else 1, -(_parse_iso(item.created_at) or ref).timestamp(), item.item_id.lower())

    candidates.sort(key=_sort_key)

    selected: list[MissionBoardIssueItem] = []
    selected_ids: set[str] = set()
    repo_counts: dict[str, int] = {}
    family_counts: dict[str, int] = {}

    def _take(item: MissionBoardIssueItem, family: str) -> None:
        selected.append(item)
        selected_ids.add(item.item_id.lower())
        rk = item.repo.lower()
        repo_counts[rk] = repo_counts.get(rk, 0) + 1
        family_counts[family] = family_counts.get(family, 0) + 1

    # Pass 1: max 1 per repo and max 1 per family, respecting cooldown exclusions.
    for item, family in candidates:
        if len(selected) >= limit:
            break
        if item.item_id.lower() in excluded or item.item_id.lower() in selected_ids:
            continue
        if repo_counts.get(item.repo.lower(), 0) >= 1 or family_counts.get(family, 0) >= 1:
            continue
        _take(item, family)

    # Pass 2: relax family cap (still max 1 per repo).
    for item, family in candidates:
        if len(selected) >= limit:
            break
        if item.item_id.lower() in excluded or item.item_id.lower() in selected_ids:
            continue
        if repo_counts.get(item.repo.lower(), 0) >= 1:
            continue
        _take(item, family)

    # Pass 3: allow up to 2 per repo.
    for item, family in candidates:
        if len(selected) >= limit:
            break
        if item.item_id.lower() in excluded or item.item_id.lower() in selected_ids:
            continue
        if repo_counts.get(item.repo.lower(), 0) >= 2:
            continue
        _take(item, family)

    # Pass 4: relax cooldown exclusions only if we still have fewer than `limit`.
    if len(selected) < limit:
        for item, family in candidates:
            if len(selected) >= limit:
                break
            if item.item_id.lower() in selected_ids:
                continue
            if repo_counts.get(item.repo.lower(), 0) >= 2:
                continue
            _take(item, family)

    for rank, item in enumerate(selected, start=1):
        item.rank = rank

    return selected, len(candidates)


async def build_weekly_mission_board_export(
    *,
    limit: int = 5,
    website_dir: Path | None = None,
    hard_exclude_item_ids: set[str] | None = None,
    repo_recency_map: dict[str, int] | None = None,
    now: datetime | None = None,
    window_start_utc: datetime | None = None,
    window_end_utc: datetime | None = None,
    concurrency: int = 5,
) -> WeeklyMissionBoardExport:
    """Scans Mission Board + Collaboration Network repos and produces a ranked WeeklyMissionBoardExport."""
    ref = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    win_end = window_end_utc.astimezone(timezone.utc) if window_end_utc else ref
    win_start = window_start_utc.astimezone(timezone.utc) if window_start_utc else (win_end - timedelta(days=7))

    projects = load_mission_board_projects(website_dir=website_dir)
    sem = asyncio.Semaphore(max(1, concurrency))
    sess = await get_session()
    hdrs = _github_headers()

    async def _fetch_one(proj: dict[str, Any]) -> RepoIssuesBundle:
        async with sem:
            return await fetch_repo_issues_bundle(proj, session=sess, headers=hdrs)

    bundles = await asyncio.gather(*(_fetch_one(p) for p in projects))
    selected, total_evaluated = score_and_select_issues(
        list(bundles),
        limit=limit,
        now=ref,
        hard_exclude_item_ids=hard_exclude_item_ids,
        repo_recency_map=repo_recency_map,
    )

    return WeeklyMissionBoardExport(
        series="mission_board",
        note="Weekly ONM Mission Board & Collaboration Network featured open issues export.",
        generated_at=ref.isoformat(),
        window=MissionBoardWindow(
            days=7,
            start_utc=win_start.isoformat(),
            end_utc=win_end.isoformat(),
        ),
        mission_board_url=config.MISSION_BOARD_URL,
        total_projects_scanned=len(projects),
        total_candidates_evaluated=total_evaluated,
        limit=limit,
        items=selected,
    )
