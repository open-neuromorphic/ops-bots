"""
Read-only cross-plane ecosystem metrics aggregator for ONM Annual / YoY Reports.

Aggregates non-Google planes:
1. GitHub org (`open-neuromorphic`) velocity & Mission Board / Collab Network issue outcomes
2. Bluesky follower & thread engagement stats (via AT Protocol)
3. Automated Social Video Editions (`onm-library/state/social_editions/*.json`)
4. Open Neuromorphic Research curation (`onm-library/state/researchbot/onr.db`)
5. Discord anonymous `joined_at` cohort growth, onboarding demand, & channel freshness
6. Website inventory, Knowledge Graph counts, live-event cadence (2023-2026), & repo commits
7. Leadership-only LLM operations footprint (`onm-library/state/llm/usage_ledger.jsonl`)
8. Optional manual CSV imports (LinkedIn Page Analytics, Discord Server Insights)

Privacy invariant: Never returns Discord snowflake IDs, usernames, personal emails,
or secret tokens in aggregated structures.
"""
from __future__ import annotations

import csv
import json
import re
import sqlite3
import subprocess
import tomllib
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

import config

DEFAULT_WEBSITE_DIR = Path.home() / "Projects/WebstormProjects/open-neuromorphic.github.io"
DEFAULT_COMMS_DIR = Path.home() / "Projects/WebstormProjects/communications"
DEFAULT_DISCORD_BOT_DIR = Path(__file__).resolve().parent.parent

_GITHUB_ISSUE_URL_RE = re.compile(
    r"https?://(?:www\.)?github\.com/([^/\s?#]+)/([^/\s?#]+)/issues/(\d+)",
    re.IGNORECASE,
)


def _load_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _load_toml_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _git_commit_count(repo_dir: Path, since_date: str, until_date: str) -> int | None:
    if not (repo_dir / ".git").exists():
        return None
    try:
        res = subprocess.run(
            [
                "git", "-C", str(repo_dir), "rev-list", "--count",
                f"--since={since_date}T00:00:00Z",
                f"--until={until_date}T23:59:59Z",
                "HEAD",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip().isdigit():
            return int(res.stdout.strip())
    except Exception:
        pass
    return None


def _git_commits_by_month(repo_dir: Path, since_date: str, until_date: str) -> dict[str, int]:
    if not (repo_dir / ".git").exists():
        return {}
    try:
        res = subprocess.run(
            [
                "git", "-C", str(repo_dir), "log",
                f"--since={since_date}T00:00:00Z",
                f"--until={until_date}T23:59:59Z",
                "--format=%cd",
                "--date=format:%Y-%m",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res.returncode == 0:
            counts = Counter(ln.strip() for ln in res.stdout.splitlines() if len(ln.strip()) == 7)
            return dict(sorted(counts.items()))
    except Exception:
        pass
    return {}


def _extract_issue_ref(url: str) -> tuple[str, str, int] | None:
    m = _GITHUB_ISSUE_URL_RE.search(str(url or ""))
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3))


def collect_github_ecosystem_metrics(
    *,
    website_dir: Path = DEFAULT_WEBSITE_DIR,
    org: str | None = None,
    start_date: str,
    end_date: str,
    prev_start_date: str,
    prev_end_date: str,
    clicked_issue_urls: list[str] | None = None,
    token: str | None = None,
    session: requests.Session | None = None,
    max_issue_checks: int = 45,
) -> dict[str, Any]:
    """Collects ONM GitHub org activity + Mission Board & featured issue resolution outcomes."""
    resolved_org = org or config.GITHUB_ORG or "open-neuromorphic"
    gh_token = token if token is not None else config.GITHUB_TOKEN
    headers: dict[str, str] = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "ONM-Annual-Report",
    }
    if gh_token:
        headers["Authorization"] = f"token {gh_token}"
    http = session or requests.Session()

    result: dict[str, Any] = {
        "org": resolved_org,
        "authenticated": bool(gh_token),
        "org_repos_summary": {},
        "org_top_repos": [],
        "org_activity": {},
        "mission_board_stars": {},
        "issue_outcomes": {},
        "local_git_commits": {},
    }

    # Local git commit counts + monthly curves (always works offline, includes private discord-bot!)
    commits_by_month: dict[str, dict[str, int]] = {}
    for label, rdir in (
        ("website", website_dir),
        ("communications", DEFAULT_COMMS_DIR),
        ("discord_bot", DEFAULT_DISCORD_BOT_DIR),
    ):
        cur_c = _git_commit_count(rdir, start_date, end_date)
        prev_c = _git_commit_count(rdir, prev_start_date, prev_end_date)
        if cur_c is not None:
            result["local_git_commits"][label] = {"current": cur_c, "previous": prev_c}
            m_map = _git_commits_by_month(rdir, start_date, end_date)
            if m_map:
                commits_by_month[label] = m_map
    if commits_by_month:
        result["local_git_commits_by_month"] = commits_by_month

    # Tracked external software stars snapshot (`data/github_stars.json`)
    stars_json = _load_json_safe(website_dir / "data" / "github_stars.json") or {}
    if isinstance(stars_json, dict) and stars_json:
        star_vals = [int(v) for v in stars_json.values() if isinstance(v, (int, float))]
        result["mission_board_stars"] = {
            "tracked_repos_count": len(star_vals),
            "total_stars": sum(star_vals),
            "top_repos": [
                {"repo": k, "stars": int(v)}
                for k, v in sorted(stars_json.items(), key=lambda kv: int(kv[1]), reverse=True)[:12]
            ],
        }

    # Gather candidate Mission Board & GA4-clicked external issue URLs
    issue_refs: dict[tuple[str, str, int], set[str]] = {}
    fetched = _load_json_safe(website_dir / "data" / "fetched_issues.json") or {}
    if isinstance(fetched, dict):
        for items in fetched.values():
            for it in items if isinstance(items, list) else []:
                ref = _extract_issue_ref(str(it.get("url") or ""))
                if ref:
                    issue_refs.setdefault(ref, set()).add("fetched_issues")

    se_dir = Path(config.STATE_DIR) / "social_editions"
    if se_dir.is_dir():
        for ed_file in sorted(se_dir.glob("mission-*.json")):
            ed = _load_json_safe(ed_file) or {}
            for item_id in ed.get("featured_item_ids") or []:
                m = re.match(r"^([^/#]+)/([^#]+)#(\d+)$", str(item_id))
                if m:
                    ref = (m.group(1), m.group(2), int(m.group(3)))
                    issue_refs.setdefault(ref, set()).add("mission_board_short")

    for url in clicked_issue_urls or []:
        ref = _extract_issue_ref(url)
        if ref and ref[0].lower() != resolved_org.lower():
            issue_refs.setdefault(ref, set()).add("ga4_clicked")

    # Prioritize GA4-clicked and Short-featured issues within rate limit cap
    ordered_refs = sorted(
        issue_refs.items(),
        key=lambda kv: (
            "ga4_clicked" in kv[1],
            "mission_board_short" in kv[1],
            "fetched_issues" in kv[1],
        ),
        reverse=True,
    )[:max_issue_checks]

    if not gh_token:
        result["status"] = "unauthenticated_partial"
        result["note"] = "Set GITHUB_TOKEN in secrets/.env for org PR/contributor stats and live issue resolution checks."
        result["issue_outcomes"] = {"checked_count": 0, "candidate_count": len(issue_refs)}
        return result

    try:
        r_repos = http.get(
            f"https://api.github.com/orgs/{resolved_org}/repos",
            headers=headers,
            params={"per_page": 100, "type": "public"},
            timeout=20,
        )
        if r_repos.status_code == 200:
            repos = r_repos.json()
            total_stars = sum(int(x.get("stargazers_count", 0) or 0) for x in repos)
            total_forks = sum(int(x.get("forks_count", 0) or 0) for x in repos)
            result["org_repos_summary"] = {
                "public_repo_count": len(repos),
                "total_stars": total_stars,
                "total_forks": total_forks,
            }
            sorted_repos = sorted(repos, key=lambda x: int(x.get("stargazers_count", 0) or 0), reverse=True)
            result["org_top_repos"] = [
                {
                    "name": x.get("name"),
                    "stars": int(x.get("stargazers_count", 0) or 0),
                    "forks": int(x.get("forks_count", 0) or 0),
                    "open_issues": int(x.get("open_issues_count", 0) or 0),
                    "pushed_at": str(x.get("pushed_at") or "")[:10],
                }
                for x in sorted_repos[:10]
            ]

            # Activity summary across key active repos using Search API (low call count!)
            q_prs = f"org:{resolved_org} is:pr is:merged merged:{start_date}..{end_date}"
            r_prs = http.get("https://api.github.com/search/issues", headers=headers, params={"q": q_prs, "per_page": 1}, timeout=20)
            q_prs_prev = f"org:{resolved_org} is:pr is:merged merged:{prev_start_date}..{prev_end_date}"
            r_prs_prev = http.get("https://api.github.com/search/issues", headers=headers, params={"q": q_prs_prev, "per_page": 1}, timeout=20)
            q_iss = f"org:{resolved_org} is:issue is:closed closed:{start_date}..{end_date}"
            r_iss = http.get("https://api.github.com/search/issues", headers=headers, params={"q": q_iss, "per_page": 1}, timeout=20)
            q_iss_prev = f"org:{resolved_org} is:issue is:closed closed:{prev_start_date}..{prev_end_date}"
            r_iss_prev = http.get("https://api.github.com/search/issues", headers=headers, params={"q": q_iss_prev, "per_page": 1}, timeout=20)

            # Quarterly PRs merged & issues closed in the reporting year
            quarterly_activity: list[dict[str, Any]] = []
            yr_str = start_date[:4]
            if end_date[:4] == yr_str:
                q_bounds = [
                    ("Q1", f"{yr_str}-01-01", f"{yr_str}-03-31"),
                    ("Q2", f"{yr_str}-04-01", f"{yr_str}-06-30"),
                    ("Q3", f"{yr_str}-07-01", f"{yr_str}-09-30"),
                    ("Q4", f"{yr_str}-10-01", f"{yr_str}-12-31"),
                ]
                for q_label, qs, qe in q_bounds:
                    if qs > end_date:
                        break
                    q_end = min(qe, end_date)
                    rq_pr = http.get(
                        "https://api.github.com/search/issues",
                        headers=headers,
                        params={"q": f"org:{resolved_org} is:pr is:merged merged:{qs}..{q_end}", "per_page": 1},
                        timeout=20,
                    )
                    rq_is = http.get(
                        "https://api.github.com/search/issues",
                        headers=headers,
                        params={"q": f"org:{resolved_org} is:issue is:closed closed:{qs}..{q_end}", "per_page": 1},
                        timeout=20,
                    )
                    quarterly_activity.append({
                        "quarter": q_label,
                        "prs_merged": int(rq_pr.json().get("total_count", 0)) if rq_pr.status_code == 200 else 0,
                        "issues_closed": int(rq_is.json().get("total_count", 0)) if rq_is.status_code == 200 else 0,
                    })

            # Unique commit authors (current vs prior -> new vs returning counts only!)
            unique_authors: set[str] = set()
            prev_unique_authors: set[str] = set()
            commit_total = 0
            recent_repos = sorted(repos, key=lambda x: str(x.get("pushed_at") or ""), reverse=True)[:5]
            for rp in recent_repos:
                rname = rp.get("name")
                for bucket_set, s_d, e_d, count_flag in (
                    (unique_authors, start_date, end_date, True),
                    (prev_unique_authors, prev_start_date, prev_end_date, False),
                ):
                    for page in range(1, 4):
                        rc = http.get(
                            f"https://api.github.com/repos/{resolved_org}/{rname}/commits",
                            headers=headers,
                            params={
                                "since": f"{s_d}T00:00:00Z",
                                "until": f"{e_d}T23:59:59Z",
                                "per_page": 100,
                                "page": page,
                            },
                            timeout=20,
                        )
                        if rc.status_code != 200:
                            break
                        batch = rc.json()
                        if not batch:
                            break
                        for cm in batch:
                            author = cm.get("author") or {}
                            login = str(author.get("login") or "")
                            if login and not login.endswith("[bot]"):
                                bucket_set.add(login)
                            if count_flag:
                                commit_total += 1
                        if len(batch) < 100:
                            break

            returning_authors = len(unique_authors & prev_unique_authors)
            new_authors = len(unique_authors - prev_unique_authors)

            result["org_activity"] = {
                "prs_merged_current": int(r_prs.json().get("total_count", 0)) if r_prs.status_code == 200 else None,
                "prs_merged_previous": int(r_prs_prev.json().get("total_count", 0)) if r_prs_prev.status_code == 200 else None,
                "issues_closed_current": int(r_iss.json().get("total_count", 0)) if r_iss.status_code == 200 else None,
                "issues_closed_previous": int(r_iss_prev.json().get("total_count", 0)) if r_iss_prev.status_code == 200 else None,
                "quarterly": quarterly_activity,
                "sampled_recent_repos": [rp.get("name") for rp in recent_repos],
                "sampled_commits": commit_total,
                "unique_human_commit_authors_count": len(unique_authors),
                "returning_human_commit_authors_count": returning_authors,
                "new_human_commit_authors_count": new_authors,
            }

        # Check outcomes of featured / GA4-clicked external Mission Board issues
        checked = 0
        closed_count = 0
        closed_in_window = 0
        total_comments = 0
        resolved_samples: list[dict[str, Any]] = []
        repos_with_closed: set[str] = set()
        for (owner, repo, num), sources in ordered_refs:
            ri = http.get(
                f"https://api.github.com/repos/{owner}/{repo}/issues/{num}",
                headers=headers,
                timeout=15,
            )
            if ri.status_code != 200:
                continue
            idata = ri.json()
            checked += 1
            state = str(idata.get("state") or "")
            closed_at = str(idata.get("closed_at") or "")[:10]
            comments = int(idata.get("comments", 0) or 0)
            total_comments += comments
            if state == "closed":
                closed_count += 1
                repos_with_closed.add(f"{owner}/{repo}")
                if start_date <= closed_at <= end_date:
                    closed_in_window += 1
                resolved_samples.append({
                    "repo": f"{owner}/{repo}",
                    "number": num,
                    "title": str(idata.get("title") or "")[:90],
                    "closed_at": closed_at,
                    "comments": comments,
                    "sources": sorted(sources),
                })

        result["issue_outcomes"] = {
            "candidate_count": len(issue_refs),
            "checked_count": checked,
            "closed_count": closed_count,
            "closed_in_window_count": closed_in_window,
            "resolution_rate_pct": round((closed_count / checked) * 100.0, 1) if checked else 0.0,
            "total_comments_on_checked": total_comments,
            "repos_with_resolved_issues": len(repos_with_closed),
            "resolved_samples": resolved_samples[:10],
        }
        result["status"] = "ok"
    except Exception as exc:
        result["status"] = "error"
        result["error"] = str(exc)

    return result


def collect_bluesky_metrics(
    *,
    start_date: str,
    end_date: str,
    handle: str | None = None,
    app_password: str | None = None,
    service_url: str | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Read-only Bluesky follower and post engagement metrics via AT Protocol."""
    bsky_handle = (handle if handle is not None else config.BLUESKY_HANDLE) or ""
    bsky_pw = (app_password if app_password is not None else config.BLUESKY_APP_PASSWORD) or ""
    bsky_base = ((service_url if service_url is not None else config.BLUESKY_SERVICE_URL) or "https://bsky.social").rstrip("/")
    if not bsky_handle or not bsky_pw:
        return {"status": "not_configured"}

    http = session or requests.Session()
    try:
        r_sess = http.post(
            f"{bsky_base}/xrpc/com.atproto.server.createSession",
            json={"identifier": bsky_handle, "password": bsky_pw},
            timeout=15,
        )
        if r_sess.status_code != 200:
            return {"status": "error", "error": f"createSession HTTP {r_sess.status_code}"}
        sdata = r_sess.json()
        did = str(sdata.get("did") or "")
        jwt = str(sdata.get("accessJwt") or "")
        pds = bsky_base
        for svc in (sdata.get("didDoc") or {}).get("service") or []:
            if isinstance(svc, dict) and svc.get("serviceEndpoint") and (
                svc.get("type") == "AtprotoPersonalDataServer" or str(svc.get("id") or "").endswith("#atproto_pds")
            ):
                pds = str(svc["serviceEndpoint"]).rstrip("/")
                break
        hdr = {"Authorization": f"Bearer {jwt}"}

        r_prof = http.get(f"{pds}/xrpc/app.bsky.actor.getProfile", params={"actor": did}, headers=hdr, timeout=15)
        prof = r_prof.json() if r_prof.status_code == 200 else {}

        posts_in_window: list[dict[str, Any]] = []
        cursor = None
        for _ in range(5):
            params: dict[str, Any] = {"actor": did, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            rf = http.get(f"{pds}/xrpc/app.bsky.feed.getAuthorFeed", params=params, headers=hdr, timeout=15)
            if rf.status_code != 200:
                break
            fdata = rf.json()
            feed = fdata.get("feed") or []
            if not feed:
                break
            for item in feed:
                if item.get("reason"):  # skip reposts
                    continue
                post = item.get("post") or {}
                rec = post.get("record") or {}
                created = str(rec.get("createdAt") or "")[:10]
                if start_date <= created <= end_date:
                    posts_in_window.append({
                        "created_at": created,
                        "text_preview": str(rec.get("text") or "")[:100].replace("\n", " "),
                        "likes": int(post.get("likeCount", 0) or 0),
                        "reposts": int(post.get("repostCount", 0) or 0),
                        "replies": int(post.get("replyCount", 0) or 0),
                        "quotes": int(post.get("quoteCount", 0) or 0),
                    })
            cursor = fdata.get("cursor")
            if not cursor:
                break

        posts_in_window.sort(key=lambda x: x["likes"] + x["reposts"] * 2 + x["replies"], reverse=True)
        return {
            "status": "ok",
            "handle": prof.get("handle") or bsky_handle,
            "followers": int(prof.get("followersCount", 0) or 0),
            "lifetime_posts": int(prof.get("postsCount", 0) or 0),
            "posts_in_window": len(posts_in_window),
            "total_likes": sum(p["likes"] for p in posts_in_window),
            "total_reposts": sum(p["reposts"] for p in posts_in_window),
            "total_replies": sum(p["replies"] for p in posts_in_window),
            "total_quotes": sum(p["quotes"] for p in posts_in_window),
            "top_posts": posts_in_window[:5],
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def collect_social_editions_metrics(
    *,
    start_date: str,
    end_date: str,
    editions_dir: Path | None = None,
) -> dict[str, Any]:
    """Summarizes automated Weekly Top Papers & Mission Board video editions published."""
    target = editions_dir or (Path(config.STATE_DIR) / "social_editions")
    if not target.is_dir():
        return {"status": "missing", "total_editions": 0}
    by_series: Counter[str] = Counter()
    platform_published: Counter[str] = Counter()
    editions_count = 0
    for f in sorted(target.glob("*.json")):
        data = _load_json_safe(f)
        if not isinstance(data, dict):
            continue
        created = str(data.get("created_at") or "")[:10]
        if created and not (start_date <= created <= end_date):
            continue
        editions_count += 1
        series = str(data.get("series") or "research")
        by_series[series] += 1
        for plat, pstate in (data.get("platforms") or {}).items():
            if isinstance(pstate, dict) and pstate.get("status") == "published":
                platform_published[plat] += 1
    return {
        "status": "ok",
        "total_editions": editions_count,
        "by_series": dict(by_series),
        "published_by_platform": dict(platform_published),
    }


def collect_onr_metrics(
    *,
    start_date: str,
    end_date: str,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Parses Open Neuromorphic Research Bot SQLite database (`onr.db`) safely."""
    target = db_path or (Path(config.STATE_DIR) / "researchbot" / "onr.db")
    if not target.is_file():
        return {"status": "missing"}
    try:
        conn = sqlite3.connect(str(target))
        cur = conn.cursor()
        rows = cur.execute("SELECT namespace, key, data FROM state_items").fetchall()
        conn.close()
    except Exception as exc:
        return {"status": "error", "error": str(exc)}

    papers_total = 0
    papers_in_window = 0
    open_license_count = 0
    statuses: Counter[str] = Counter()
    licenses: Counter[str] = Counter()
    total_flames = 0
    total_thread_msgs = 0
    participant_set: set[str] = set()
    scored_papers: list[dict[str, Any]] = []

    stats_by_key: dict[str, dict[str, Any]] = {}
    paper_rows: list[tuple[str, dict[str, Any]]] = []
    for ns, key, raw in rows:
        try:
            d = json.loads(raw) if isinstance(raw, str) else {}
        except Exception:
            continue
        if ns == "onr_stats":
            stats_by_key[str(key)] = d
        elif ns == "onr_papers":
            paper_rows.append((str(key), d))

    for key, d in paper_rows:
        papers_total += 1
        st = stats_by_key.get(key) or {}
        proposed = str(st.get("proposed_at") or d.get("proposed_at") or "")[:10]
        pub = str(d.get("published_date") or "")[:10]
        ref_date = proposed or pub
        in_win = (start_date <= ref_date <= end_date) if ref_date else True
        if in_win:
            papers_in_window += 1
        is_open = bool(d.get("is_open_license"))
        if is_open:
            open_license_count += 1
        lic = str(d.get("license") or "unknown")
        if lic:
            licenses[lic[:60]] += 1
        status_val = str(st.get("status") or d.get("status") or "ingested")
        statuses[status_val] += 1

        flames = int(st.get("thumbs_up") or st.get("flame_count") or d.get("flame_count") or 0)
        tmsgs = int(st.get("thread_messages") or d.get("thread_messages") or 0)
        parts = st.get("participants") or d.get("participants") or []
        if in_win:
            total_flames += flames
            total_thread_msgs += tmsgs
            for p in parts:
                if p:
                    participant_set.add(str(p))
        if flames > 0 or tmsgs > 0:
            scored_papers.append({
                "arxiv_id": str(d.get("arxiv_id") or key),
                "title": str(d.get("title") or key)[:100],
                "flames": flames,
                "thread_messages": tmsgs,
                "date": ref_date,
            })

    scored_papers.sort(key=lambda x: (x["flames"], x["thread_messages"]), reverse=True)
    return {
        "status": "ok",
        "papers_total_in_db": papers_total,
        "stats_records_in_db": len(stats_by_key),
        "papers_in_window": papers_in_window,
        "open_license_count": open_license_count,
        "open_license_pct": round((open_license_count / papers_total) * 100.0, 1) if papers_total else 0.0,
        "statuses": dict(statuses),
        "total_votes_flames": total_flames,
        "total_thread_messages": total_thread_msgs,
        "unique_discussion_participants": len(participant_set),
        "top_engaged_papers": scored_papers[:5],
    }


_PUBLIC_CATEGORY_KEYWORDS = ("start here", "open source projects", "research", "hosted", "local-communities")
_PRIVATE_CHANNEL_KEYWORDS = (
    "leadership",
    "fellows",
    "members",
    "community-standards-admin",
    "research-reviewers",
    "research-review-test",
    "event-coordination",
    "social-media",
    "content-development",
    "tech-contributors",
    "hardware-software-curation",
    "infrastructure",
    "taxonomy-dev",
    "-internal",
    "snn-book-internal",
)


def _scan_local_internal_discord_counts(year_prefix: str) -> dict[str, int]:
    """Counts anonymized internal/volunteer messages archived in local sources/discord/."""
    d_dir = Path(config.DISCORD_LOGS_DIR)
    if not d_dir.is_dir():
        return {}
    counts: dict[str, int] = {}
    pat = re.compile(rf"^\[{re.escape(year_prefix)}-\d{{2}}-\d{{2}}", re.MULTILINE)
    for sub in sorted(d_dir.iterdir()):
        if not sub.is_dir():
            continue
        tot = 0
        for f in sorted(sub.glob(f"{year_prefix}-*.txt")):
            try:
                tot += len(pat.findall(f.read_text(encoding="utf-8", errors="ignore")))
            except Exception:
                continue
        if tot > 0:
            counts[sub.name] = tot
    return dict(sorted(counts.items(), key=lambda kv: kv[1], reverse=True))


def collect_discord_annual_metrics(
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    include_live: bool = True,
    cross_plane_path: Path | None = None,
    members_override: list[dict[str, Any]] | None = None,
    public_channel_messages_override: dict[str, list[dict[str, Any]]] | None = None,
    max_pages_per_channel: int = 25,
) -> dict[str, Any]:
    """
    Aggregates Discord growth, onboarding demand, and anonymous public channel message
    activity strictly WITHOUT storing or returning snowflake IDs, usernames, or message text.
    """
    cp_file = cross_plane_path or (Path(config.META_DIR) / "cross_plane_state.json")
    cp = _load_json_safe(cp_file) or {}
    d_cp = cp.get("discord") or {}
    eff_start = start_date or f"{datetime.now(timezone.utc).year}-01-01"
    eff_end = end_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    stale_channels: list[dict[str, Any]] = []
    total_visible_channels = 0
    active_threads = 0
    for cat, ch_list in (d_cp.get("visible_channels_by_category") or {}).items():
        for ch in ch_list or []:
            total_visible_channels += 1
            active_threads += int(ch.get("active_threads", 0) or 0)
            dsa = ch.get("days_since_activity")
            if isinstance(dsa, int) and dsa >= 90:
                stale_channels.append({"category": cat, "name": ch.get("name"), "days_since_activity": dsa})
    stale_channels.sort(key=lambda x: x["days_since_activity"], reverse=True)

    joined_by_month: dict[str, int] = {}
    join_source = "unavailable"
    members_data = members_override
    client = None
    if include_live and (members_data is None or public_channel_messages_override is None):
        try:
            from ops.discord_inspect import ReadOnlyDiscordClient, _load_candidate_tokens

            tokens = _load_candidate_tokens()
            if tokens and config.DISCORD_GUILD_ID:
                client = ReadOnlyDiscordClient(tokens[0][1], config.DISCORD_GUILD_ID)
        except Exception:
            client = None

    if members_data is None and client is not None:
        try:
            fetched, _ = client.paginate_members()
            if fetched is not None:
                members_data = fetched
        except Exception:
            members_data = None

    if members_data is not None:
        counts: Counter[str] = Counter()
        for m in members_data:
            user = m.get("user") or {}
            if user.get("bot"):
                continue
            ja = str(m.get("joined_at") or "")
            if len(ja) >= 7:
                counts[ja[:7]] += 1
        joined_by_month = dict(sorted(counts.items()))
        join_source = "live_api_joined_at_retained_members"

    # Anonymous public & OSS project channel activity over the reporting year
    public_activity: dict[str, Any] = {}
    raw_by_ch: dict[str, list[dict[str, Any]]] | None = public_channel_messages_override
    capped_channels: list[str] = []

    if raw_by_ch is None and client is not None:
        raw_by_ch = {}
        try:
            all_chans = client.get_channels()
            cat_names = {str(c.get("id")): str(c.get("name") or "") for c in all_chans if c.get("type") == 4}
            from ops.discord_inspect import snowflake_to_iso

            for ch in all_chans:
                if ch.get("type") not in (0, 5):
                    continue
                cname = str(ch.get("name") or "")
                cname_low = cname.lower()
                cat_low = cat_names.get(str(ch.get("parent_id") or ""), "").lower()
                if any(pk in cname_low for pk in _PRIVATE_CHANNEL_KEYWORDS):
                    continue
                if "onm volunteer" in cat_low or "archive" in cat_low or cat_low.endswith("onm"):
                    continue
                if not any(kw in cat_low for kw in _PUBLIC_CATEGORY_KEYWORDS) and "general" not in cname_low:
                    continue

                ch_msgs: list[dict[str, Any]] = []
                before_id: str | None = None
                hit_cap = False
                for page_idx in range(max_pages_per_channel):
                    params: dict[str, Any] = {"limit": 100}
                    if before_id:
                        params["before"] = before_id
                    st, batch = client.get(f"/channels/{ch['id']}/messages", params=params)
                    if st != 200 or not isinstance(batch, list) or not batch:
                        break
                    ch_msgs.extend(batch)
                    oldest_date = snowflake_to_iso(batch[-1].get("id")) or ""
                    before_id = str(batch[-1].get("id"))
                    if oldest_date and oldest_date < eff_start:
                        break
                    if len(batch) < 100:
                        break
                    if page_idx == max_pages_per_channel - 1:
                        hit_cap = True
                if hit_cap:
                    capped_channels.append(cname)
                raw_by_ch[cname] = ch_msgs
        except Exception:
            raw_by_ch = None

    if raw_by_ch is not None:
        from ops.discord_inspect import snowflake_to_iso

        msg_by_month: Counter[str] = Counter()
        global_human_authors: set[str] = set()
        total_human_msgs = 0
        total_bot_msgs = 0
        per_channel: list[dict[str, Any]] = []

        for cname, msgs in raw_by_ch.items():
            h_cnt = 0
            b_cnt = 0
            ch_authors: set[str] = set()
            for msg in msgs:
                m_date = str(msg.get("timestamp") or "")[:10] or (snowflake_to_iso(msg.get("id")) or "")
                if not m_date or not (eff_start <= m_date <= eff_end):
                    continue
                author = msg.get("author") or {}
                if author.get("bot"):
                    b_cnt += 1
                    total_bot_msgs += 1
                else:
                    h_cnt += 1
                    total_human_msgs += 1
                    aid = str(author.get("id") or "")
                    if aid:
                        ch_authors.add(aid)
                        global_human_authors.add(aid)
                    msg_by_month[m_date[:7]] += 1
            if h_cnt > 0 or b_cnt > 0:
                per_channel.append({
                    "channel": cname,
                    "human_messages": h_cnt,
                    "bot_messages": b_cnt,
                    "unique_human_authors": len(ch_authors),
                    "capped": cname in capped_channels,
                })
        per_channel.sort(key=lambda x: x["human_messages"], reverse=True)
        public_activity = {
            "status": "ok",
            "channels_scanned": len(raw_by_ch),
            "human_messages": total_human_msgs,
            "bot_messages": total_bot_msgs,
            "unique_human_authors": len(global_human_authors),
            "capped_channels": capped_channels,
            "human_messages_by_month": dict(sorted(msg_by_month.items())),
            "top_channels": per_channel[:15],
        }

    internal_counts = _scan_local_internal_discord_counts(eff_start[:4])

    return {
        "captured_at": d_cp.get("captured_at"),
        "human_members": d_cp.get("human_members"),
        "bot_members": d_cp.get("bot_members"),
        "self_tagged_pct": d_cp.get("self_tagged_pct"),
        "onboarding_prompts": d_cp.get("onboarding_prompts") or [],
        "visible_channels_count": total_visible_channels,
        "active_threads_count": active_threads,
        "stale_channels_90d_plus": stale_channels,
        "retained_joins_by_month": joined_by_month,
        "joins_source": join_source,
        "public_activity": public_activity,
        "internal_volunteer_message_counts_leadership_only": internal_counts,
    }


def _scan_content_dates_by_year(base_dir: Path, recursive: bool = False) -> dict[str, int]:
    counts: Counter[str] = Counter()
    if not base_dir.is_dir():
        return {}
    items = (
        list(base_dir.rglob("index.md"))
        if recursive
        else [d / "index.md" for d in base_dir.iterdir() if d.is_dir() and (d / "index.md").is_file()]
    )
    for p in items:
        if any(part.startswith("_") for part in p.relative_to(base_dir).parts):
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"^(?:date|start_datetime)\s*:\s*['\"]?(\d{4})", txt, re.MULTILINE)
        yr = m.group(1) if m else "undated"
        counts[yr] += 1
    return dict(sorted(counts.items()))


def collect_website_inventory_and_cadence(
    *,
    website_dir: Path = DEFAULT_WEBSITE_DIR,
    communications_dir: Path = DEFAULT_COMMS_DIR,
) -> dict[str, Any]:
    """Reads website SSOTs, partner pipeline counts, governance, and 2023-2026 event cadence."""
    sg = _load_json_safe(website_dir / "data" / "site_graph.json") or {}
    gov = _load_toml_safe(website_dir / "data" / "governance.toml")
    supporters = _load_toml_safe(website_dir / "data" / "supporters.toml")
    projects = _load_toml_safe(website_dir / "data" / "community_projects.toml")
    town_halls = _load_toml_safe(website_dir / "data" / "town_halls.toml")
    orgs = _load_toml_safe(website_dir / "data" / "organizations.toml")
    pipeline = _load_json_safe(Path(config.META_DIR) / "partner_pipeline.json") or {}

    th_by_year: Counter[str] = Counter()
    for ev in town_halls.get("past_events") or []:
        yr = str(ev.get("date") or "")[:4]
        if yr.isdigit():
            th_by_year[yr] += 1

    initiatives_by_state: dict[str, list[str]] = {}
    for slug, info in sorted((sg.get("initiatives") or {}).items()):
        if isinstance(info, dict):
            initiatives_by_state.setdefault(str(info.get("state") or "unknown"), []).append(slug)

    partners = pipeline.get("partners") or []
    partner_stages: Counter[str] = Counter(str(p.get("stage") or "unknown") for p in partners if isinstance(p, dict))
    active_partners = [p for p in partners if isinstance(p, dict) and p.get("website_status") == "active"]
    preview_partners = [p for p in partners if isinstance(p, dict) and p.get("website_status") in ("preview", "stashed")]

    return {
        "site_graph_counts": (sg.get("meta") or {}).get("counts") or {},
        "contributors_directory_counts": (sg.get("contributors") or {}).get("directory_counts") or {},
        "organizations_count": len(orgs.get("organizations") or []),
        "foundational_supporters_count": len(supporters.get("foundational") or []),
        "mission_board_projects_count": len(projects.get("projects") or []),
        "governance": {
            "core_leadership_team_count": len(gov.get("core_leadership_team") or []),
            "voting_members_count": len(gov.get("voting_members") or []),
            "founders_count": len(gov.get("founders") or []),
            "initiatives_by_state": initiatives_by_state,
            "charter_present": (communications_dir / "ONM-Organisational-Charter.md").is_file(),
            "policy_docs": sorted(
                p.name for p in (communications_dir / "policies").glob("*.md")
            ) if (communications_dir / "policies").is_dir() else [],
        },
        "partner_pipeline_leadership_only": {
            "total": len(partners),
            "active_count": len(active_partners),
            "preview_count": len(preview_partners),
            "by_stage": dict(partner_stages),
        },
        "content_cadence_by_year": {
            "workshops": _scan_content_dates_by_year(website_dir / "content" / "workshops", recursive=False),
            "hacking_hours": _scan_content_dates_by_year(website_dir / "content" / "neuromorphic-computing" / "hacking-hours", recursive=True),
            "student_talks": _scan_content_dates_by_year(website_dir / "content" / "neuromorphic-computing" / "student-talks", recursive=True),
            "town_halls": dict(sorted(th_by_year.items())),
            "blog_posts": _scan_content_dates_by_year(website_dir / "content" / "blog", recursive=False),
        },
    }


def collect_llm_ops_summary(
    *,
    start_date: str,
    end_date: str,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Leadership-only summary of bot LLM spend and call volume (`usage_ledger.jsonl`)."""
    target = ledger_path or (Path(config.STATE_DIR) / "llm" / "usage_ledger.jsonl")
    if not target.is_file():
        return {"status": "missing"}
    calls = 0
    total_cost_usd = 0.0
    total_tokens = 0
    by_model: Counter[str] = Counter()
    try:
        for line in target.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            ts = str(row.get("timestamp") or row.get("ts") or "")[:10]
            if ts and not (start_date <= ts <= end_date):
                continue
            calls += 1
            total_cost_usd += float(row.get("cost_usd") or row.get("estimated_cost_usd") or 0.0)
            row_total_tok = row.get("total_tokens")
            if row_total_tok is None:
                row_total_tok = int(row.get("input_tokens") or 0) + int(row.get("output_tokens") or 0)
            total_tokens += int(row_total_tok or 0)
            by_model[str(row.get("model") or "unknown")] += 1
        return {
            "status": "ok",
            "calls": calls,
            "total_tokens": total_tokens,
            "estimated_cost_usd": round(total_cost_usd, 4),
            "by_model": dict(by_model),
        }
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def parse_optional_manual_csvs(csv_dir: Path | None) -> dict[str, Any]:
    """Parses optional LinkedIn Page Analytics & Discord Server Insights CSV exports."""
    out: dict[str, Any] = {}
    if not csv_dir or not csv_dir.is_dir():
        return out
    for p in sorted(csv_dir.rglob("*.csv")):
        low = p.name.lower()
        if "linkedin" in low:
            try:
                with p.open("r", encoding="utf-8-sig", newline="") as f:
                    rows = list(csv.DictReader(f))
                out.setdefault("linkedin", []).append({"file": p.name, "row_count": len(rows)})
            except Exception:
                continue
        elif "discord" in low:
            try:
                with p.open("r", encoding="utf-8-sig", newline="") as f:
                    rows = list(csv.DictReader(f))
                out.setdefault("discord_insights", []).append({"file": p.name, "row_count": len(rows)})
            except Exception:
                continue
    return out
