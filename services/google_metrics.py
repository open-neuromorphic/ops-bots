"""
Google Search Console (GSC) & Google Analytics 4 (GA4) telemetry service for ONM.

Design invariants:
- Zero extra third-party dependencies beyond already-installed `google-auth`,
  `google-auth-oauthlib`, and `requests` (uses `AuthorizedSession` over REST).
- Strict least-privilege token separation:
  - Read-only snapshots & GA4 funnel queries use `token_metrics.json`
    (`webmasters.readonly` + `analytics.readonly`).
  - GA4 Admin / GSC write mutations require explicit `write=True` backed by
    `token_metrics_write.json` (`webmasters` + `analytics.edit`) OR a service
    account with Editor/Full access, AND default to `dry_run=True`.
- Never log or print raw tokens, refresh tokens, client secrets, or private keys.
"""
from __future__ import annotations

import csv
import os
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

import config
from utils import google_api_utils

GSC_WEBMASTERS_BASE = "https://searchconsole.googleapis.com/webmasters/v3"
GSC_INSPECTION_BASE = "https://searchconsole.googleapis.com/v1"
GA4_DATA_V1BETA = "https://analyticsdata.googleapis.com/v1beta"
GA4_DATA_V1ALPHA = "https://analyticsdata.googleapis.com/v1alpha"
GA4_ADMIN_V1BETA = "https://analyticsadmin.googleapis.com/v1beta"
GA4_ADMIN_V1ALPHA = "https://analyticsadmin.googleapis.com/v1alpha"

DEFAULT_TIMEOUT_SECONDS = 30


class GoogleMetricsError(RuntimeError):
    """Actionable error raised on Google Search Console / GA4 API failures."""

    def __init__(self, message: str, *, status_code: int | None = None, api_hint: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.api_hint = api_hint


def _extract_error_hint(status_code: int, body_text: str, url: str) -> str:
    low = body_text.lower()
    if "service_disabled" in low or "has not been used in project" in low or "is disabled" in low:
        if "analyticsdata" in url or "analyticsdata" in low:
            return "Enable 'Google Analytics Data API' (analyticsdata.googleapis.com) in GCP project."
        if "analyticsadmin" in url or "analyticsadmin" in low:
            return "Enable 'Google Analytics Admin API' (analyticsadmin.googleapis.com) in GCP project."
        if "searchconsole" in url or "webmasters" in low:
            return "Enable 'Google Search Console API' (searchconsole.googleapis.com) in GCP project."
    if status_code == 403 and ("insufficient" in low or "permission" in low):
        if "analyticsadmin" in url:
            return "Grant Viewer (read) or Editor (write) role on the GA4 property in GA4 Admin -> Property Access Management."
        if "analyticsdata" in url:
            return "Grant Viewer role on the GA4 property in GA4 Admin -> Property Access Management."
        if "searchconsole" in url:
            return "Verify account/service-account access in Google Search Console -> Settings -> Users and permissions."
    return ""


def load_metrics_credentials(
    *,
    write: bool = False,
    allow_interactive: bool = False,
    token_file: str | None = None,
    service_account_file: str | None = None,
):
    """Load credentials for GSC + GA4 with strict read-only vs read-write separation."""
    scopes = list(config.METRICS_WRITE_SCOPES if write else config.METRICS_READONLY_SCOPES)
    sa_path = service_account_file or config.METRICS_SERVICE_ACCOUNT_FILE
    if sa_path and os.path.isfile(sa_path):
        return service_account.Credentials.from_service_account_file(sa_path, scopes=scopes)

    resolved_token = token_file or (config.METRICS_WRITE_TOKEN_FILE if write else config.METRICS_TOKEN_FILE)
    try:
        return google_api_utils.get_credentials(resolved_token, scopes, allow_interactive=allow_interactive)
    except RuntimeError as exc:
        flag = " --write" if write else ""
        raise GoogleMetricsError(
            f"Google metrics credentials missing or expired at '{resolved_token}'. "
            f"Run '.venv/bin/python ops/auth_metrics.py{flag}' interactively to authenticate."
        ) from exc


def build_authorized_session(*, write: bool = False, creds: Any | None = None) -> AuthorizedSession:
    credentials = creds if creds is not None else load_metrics_credentials(write=write, allow_interactive=False)
    return AuthorizedSession(credentials)


def _request_json(
    session: Any,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    resp = session.request(method, url, params=params, json=json_body, timeout=timeout)
    if resp.status_code >= 400:
        detail = ""
        try:
            payload = resp.json()
            err = payload.get("error") or {}
            detail = str(err.get("message") or payload)
        except Exception:
            detail = (resp.text or "")[:400]
        hint = _extract_error_hint(resp.status_code, detail, url)
        msg = f"HTTP {resp.status_code} calling {method} {url}: {detail}"
        if hint:
            msg = f"{msg} | Hint: {hint}"
        raise GoogleMetricsError(msg, status_code=resp.status_code, api_hint=hint or None)
    if not resp.content:
        return {}
    return resp.json()


def _date_window(days: int, end_offset_days: int = 0) -> tuple[str, str]:
    end_d = date.today() - timedelta(days=end_offset_days)
    start_d = end_d - timedelta(days=max(days, 1) - 1)
    return start_d.isoformat(), end_d.isoformat()


def _pct_delta(current: float, previous: float) -> float | None:
    if previous == 0:
        return None
    return round(((current - previous) / previous) * 100.0, 2)


_AI_SOURCE_RE = re.compile(
    r"(chatgpt|openai|gemini|claude|perplexity|copilot|deepseek|meta\.ai|you\.com|phind)",
    re.IGNORECASE,
)

_HARDWARE_VENDOR_DOMAINS = (
    "intel.com",
    "intel-ncl.atlassian.net",
    "innatera.com",
    "neucom.ai",
    "appliedbrainresearch.com",
    "synsense.ai",
    "brainchip.com",
    "brainchipinc.com",
    "research.ibm.com",
    "ibm.com",
    "tu-dresden.de",
    "imec-publications.be",
    "imec-int.com",
    "wiki.ebrains.eu",
    "ebrains.eu",
    "redwood.berkeley.edu",
    "rug.nl",
    "prophesee.ai",
    "inivation.com",
    "gr-ai.com",
    "grc.com",
)

_SCIENTIFIC_DOMAINS = (
    "arxiv.org",
    "ieeexplore.ieee.org",
    "doi.org",
    "scholar.google.com",
    "science.org",
    "nature.com",
    "frontiersin.org",
    "openreview.net",
    "proceedings.neurips.cc",
    "jmlr.org",
    "acm.org",
    "springer.com",
    "sciencedirect.com",
    "biorxiv.org",
    "diva-portal.org",
    "zenodo.org",
    "pubmed.ncbi.nlm.nih.gov",
    "ncbi.nlm.nih.gov",
)

_MEDIA_SOCIAL_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "linkedin.com",
    "bsky.app",
    "x.com",
    "twitter.com",
    "mastodon.social",
    "reddit.com",
)

_OSS_DOCS_INDICATORS = (
    "readthedocs.io",
    "readthedocs.org",
    "github.io",
    "docs.rs",
    "pypi.org",
    "lava-nc.org",
    "briansimulator.org",
    "neuroir.org",
    "nengo.ai",
    "nest-simulator.org",
    "rockpool.ai",
    "fzenke.net",
    "project-phasor.org",
    "genn-team.github.io",
    "tonic.readthedocs.io",
)


def classify_outbound_link(link_domain: str, link_url: str = "") -> str:
    """Deterministically classifies an outbound GA4 click into one of ONM's ecosystem buckets."""
    dom = str(link_domain or "").strip().lower().lstrip("www.")
    url = str(link_url or "").strip().lower()
    if "discord.gg" in dom or dom == "discord.com" or "discord.gg/" in url:
        return "discord_community"
    if dom in ("github.com", "github.dev", "gitlab.com", "codeberg.org") or "github.com/" in url:
        if "github.com/open-neuromorphic" in url or "github.dev/open-neuromorphic" in url:
            return "github_onm"
        if "/issues" in url or "/pull" in url:
            return "github_ecosystem_issues"
        return "github_ecosystem_repo"
    if any(dom == d or dom.endswith(f".{d}") for d in _MEDIA_SOCIAL_DOMAINS):
        return "media_and_social"
    if any(dom == d or dom.endswith(f".{d}") for d in _SCIENTIFIC_DOMAINS):
        return "scientific_literature"
    if any(dom == d or dom.endswith(f".{d}") or d in dom for d in _OSS_DOCS_INDICATORS):
        return "oss_docs"
    if any(dom == d or dom.endswith(f".{d}") for d in _HARDWARE_VENDOR_DOMAINS):
        return "hardware_vendors_and_labs"
    return "other"


def classify_page_section(page_path: str) -> str:
    """Maps a GA4 `pagePath` to its canonical ONM content pillar."""
    p = str(page_path or "").strip().lower()
    if p in ("", "/"):
        return "homepage"
    if p.startswith("/neuromorphic-computing/hardware"):
        return "hardware_guides"
    if p.startswith("/neuromorphic-computing/software/hacking-hours"):
        return "workshops_and_talks"
    if p.startswith("/neuromorphic-computing/software"):
        return "software_guides"
    if p.startswith("/neuromorphic-computing/organizations"):
        return "ecosystem_and_governance"
    if p.startswith("/neuromorphic-computing/research"):
        return "research_onr"
    if p.startswith("/neuromorphic-computing/hacking-hours") or p.startswith("/neuromorphic-computing/student-talks") or p.startswith("/workshops"):
        return "workshops_and_talks"
    if p in ("/neuromorphic-computing/", "/neuromorphic-computing"):
        return "hub"
    if p.startswith("/blog"):
        return "blog"
    if p.startswith("/getting-involved/solving-neuromorphic-computings-key-challenges"):
        return "mission_board"
    if p.startswith("/getting-involved") or p.startswith("/volunteer-opportunities"):
        return "getting_involved"
    if p.startswith("/supporters") or p.startswith("/ecosystem") or p.startswith("/about") or p.startswith("/contributors"):
        return "ecosystem_and_governance"
    return "other"


def classify_issue_surface(page_path: str) -> str:
    """Attributes a GitHub `/issues` or `/pull` outbound click to its ONM website surface."""
    p = str(page_path or "").strip().lower()
    if p.startswith("/getting-involved/solving-neuromorphic-computings-key-challenges"):
        return "mission_board_page"
    if p.startswith("/neuromorphic-computing/software/hacking-hours"):
        return "other"
    if p.startswith("/neuromorphic-computing/software/"):
        return "software_mission_board_promo"
    if p in ("", "/"):
        return "homepage_live_widget"
    if p.startswith("/blog/"):
        return "blog"
    if p.startswith("/neuromorphic-computing/hardware"):
        return "hardware_guides"
    if p.startswith("/volunteer-opportunities"):
        return "volunteer_opportunities"
    return "other"


def parse_gsc_links_csv(csv_dir: Path | None) -> dict[str, Any] | None:
    """Optionally imports Google Search Console Links CSV exports (not exposed via REST API)."""
    if not csv_dir or not csv_dir.is_dir():
        return None
    candidates = sorted(
        p for p in csv_dir.rglob("*.csv")
        if any(tok in p.name.lower() for tok in ("gsc", "linking", "backlink", "links"))
    )
    if not candidates:
        return None
    parsed: list[dict[str, Any]] = []
    for path in candidates:
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            if not rows:
                continue
            headers = list(rows[0].keys())
            edu_ac_count = 0
            org_count = 0
            top_sites: list[dict[str, Any]] = []
            site_col = headers[0]
            count_col = headers[1] if len(headers) > 1 else None
            for r in rows:
                site = str(r.get(site_col) or "").strip().lower()
                if any(site.endswith(sfx) for sfx in (".edu", ".ac.uk", ".ac.jp", ".edu.au")) or ".edu/" in site:
                    edu_ac_count += 1
                if site.endswith(".org"):
                    org_count += 1
                if len(top_sites) < 25:
                    top_sites.append({
                        "site": site,
                        "links": r.get(count_col) if count_col else None,
                    })
            parsed.append({
                "file": path.name,
                "total_rows": len(rows),
                "edu_or_ac_count": edu_ac_count,
                "org_count": org_count,
                "top_rows": top_sites,
            })
        except Exception:
            continue
    return {"files": parsed} if parsed else None


# ---------------------------------------------------------------------------
# Google Search Console Client
# ---------------------------------------------------------------------------


class GSCClient:
    """Thin REST client for Google Search Console (read-only default, gated writes)."""

    def __init__(self, session: Any, *, allow_write: bool = False):
        self.session = session
        self.allow_write = allow_write

    def list_sites(self) -> list[dict[str, Any]]:
        data = _request_json(self.session, "GET", f"{GSC_WEBMASTERS_BASE}/sites")
        return list(data.get("siteEntry") or [])

    def resolve_site_url(self, preferred: str | None = None) -> str:
        sites = self.list_sites()
        site_urls = [str(s.get("siteUrl") or "") for s in sites if s.get("siteUrl")]
        if preferred and preferred in site_urls:
            return preferred
        if preferred:
            stripped = preferred.rstrip("/")
            for candidate in site_urls:
                if candidate.rstrip("/") == stripped:
                    return candidate
            domain = stripped.replace("https://", "").replace("http://", "")
            sc_domain = f"sc-domain:{domain}"
            if sc_domain in site_urls:
                return sc_domain
        for candidate in site_urls:
            if "open-neuromorphic.org" in candidate:
                return candidate
        if preferred:
            return preferred
        raise GoogleMetricsError("No verified Search Console sites found for the authenticated account.")

    def query_search_analytics(
        self,
        site_url: str,
        *,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
        row_limit: int = 100,
        dimension_filter_groups: list[dict[str, Any]] | None = None,
        search_type: str = "web",
        scope: str | None = None,
    ) -> list[dict[str, Any]]:
        encoded_site = quote(site_url, safe="")
        body: dict[str, Any] = {
            "startDate": start_date,
            "endDate": end_date,
            "rowLimit": row_limit,
            "type": search_type,
        }
        if dimensions:
            body["dimensions"] = dimensions
        if dimension_filter_groups:
            body["dimensionFilterGroups"] = dimension_filter_groups
        if scope:
            body["scope"] = scope
        data = _request_json(
            self.session,
            "POST",
            f"{GSC_WEBMASTERS_BASE}/sites/{encoded_site}/searchAnalytics/query",
            json_body=body,
        )
        return list(data.get("rows") or [])

    def list_sitemaps(self, site_url: str) -> list[dict[str, Any]]:
        encoded_site = quote(site_url, safe="")
        data = _request_json(self.session, "GET", f"{GSC_WEBMASTERS_BASE}/sites/{encoded_site}/sitemaps")
        return list(data.get("sitemap") or [])

    def inspect_url(self, site_url: str, inspection_url: str) -> dict[str, Any]:
        return _request_json(
            self.session,
            "POST",
            f"{GSC_INSPECTION_BASE}/urlInspection/index:inspect",
            json_body={"inspectionUrl": inspection_url, "siteUrl": site_url},
        )

    def submit_sitemap(self, site_url: str, feedpath: str, *, dry_run: bool = True) -> dict[str, Any]:
        if dry_run:
            return {"dry_run": True, "action": "submit_sitemap", "site_url": site_url, "feedpath": feedpath}
        if not self.allow_write:
            raise GoogleMetricsError(
                "submit_sitemap requires write credentials (`allow_write=True` with `webmasters` scope)."
            )
        encoded_site = quote(site_url, safe="")
        encoded_feed = quote(feedpath, safe="")
        _request_json(self.session, "PUT", f"{GSC_WEBMASTERS_BASE}/sites/{encoded_site}/sitemaps/{encoded_feed}")
        return {"dry_run": False, "action": "submit_sitemap", "site_url": site_url, "feedpath": feedpath, "status": "submitted"}

    def analyze_cannibalization(
        self,
        site_url: str,
        *,
        keyword: str = "neuromorphic computing",
        days: int = 28,
        row_limit: int = 250,
    ) -> dict[str, Any]:
        # GSC has a ~2 day lag; anchor end_date 2 days ago for stable full-day totals.
        start_date, end_date = _date_window(days, end_offset_days=2)
        rows = self.query_search_analytics(
            site_url,
            start_date=start_date,
            end_date=end_date,
            dimensions=["query", "page"],
            row_limit=row_limit,
            dimension_filter_groups=[
                {
                    "filters": [
                        {
                            "dimension": "query",
                            "operator": "contains",
                            "expression": keyword,
                        }
                    ]
                }
            ],
        )
        by_query: dict[str, list[dict[str, Any]]] = {}
        by_page: dict[str, dict[str, Any]] = {}
        for r in rows:
            keys = r.get("keys") or ["", ""]
            q = str(keys[0])
            page = str(keys[1]) if len(keys) > 1 else ""
            clicks = float(r.get("clicks", 0))
            impressions = float(r.get("impressions", 0))
            ctr = round(float(r.get("ctr", 0)) * 100.0, 2)
            pos = round(float(r.get("position", 0)), 2)
            entry = {"page": page, "clicks": int(clicks), "impressions": int(impressions), "ctr_pct": ctr, "position": pos}
            by_query.setdefault(q, []).append(entry)

            agg = by_page.setdefault(page, {"page": page, "clicks": 0, "impressions": 0, "weighted_pos": 0.0, "queries": 0})
            agg["clicks"] += int(clicks)
            agg["impressions"] += int(impressions)
            agg["weighted_pos"] += pos * impressions
            agg["queries"] += 1

        page_summary = []
        for agg in by_page.values():
            impr = agg["impressions"]
            avg_pos = round(agg["weighted_pos"] / impr, 2) if impr else 0.0
            ctr_pct = round((agg["clicks"] / impr) * 100.0, 2) if impr else 0.0
            page_summary.append({
                "page": agg["page"],
                "clicks": agg["clicks"],
                "impressions": impr,
                "ctr_pct": ctr_pct,
                "avg_position": avg_pos,
                "matching_queries": agg["queries"],
            })
        page_summary.sort(key=lambda x: (x["impressions"], x["clicks"]), reverse=True)

        cannibalized_queries = []
        for q, pages in by_query.items():
            pages_sorted = sorted(pages, key=lambda x: (x["impressions"], x["clicks"]), reverse=True)
            total_impr = sum(p["impressions"] for p in pages_sorted)
            if len(pages_sorted) > 1 and total_impr > 0:
                top_share = round((pages_sorted[0]["impressions"] / total_impr) * 100.0, 1)
                cannibalized_queries.append({
                    "query": q,
                    "total_impressions": total_impr,
                    "total_clicks": sum(p["clicks"] for p in pages_sorted),
                    "competing_pages_count": len(pages_sorted),
                    "top_page_impression_share_pct": top_share,
                    "pages": pages_sorted[:5],
                })
        cannibalized_queries.sort(key=lambda x: x["total_impressions"], reverse=True)

        return {
            "keyword": keyword,
            "date_range": {"start_date": start_date, "end_date": end_date},
            "total_query_page_rows": len(rows),
            "pages_competing_for_keyword": page_summary[:20],
            "multi_page_queries": cannibalized_queries[:20],
        }

    def summarize_seo_snapshot(
        self,
        site_url: str,
        *,
        days: int = 28,
        hub_path_prefix: str | None = None,
    ) -> dict[str, Any]:
        hub_prefix = hub_path_prefix or config.ANALYTICS_HUB_PATH_PREFIX
        start_date, end_date = _date_window(days, end_offset_days=2)
        prev_end = date.fromisoformat(start_date) - timedelta(days=1)
        prev_start = prev_end - timedelta(days=max(days, 1) - 1)

        def _totals(s_date: str, e_date: str) -> dict[str, Any]:
            rows = self.query_search_analytics(site_url, start_date=s_date, end_date=e_date, dimensions=[], row_limit=1)
            if not rows:
                return {"clicks": 0, "impressions": 0, "ctr_pct": 0.0, "position": 0.0}
            r = rows[0]
            return {
                "clicks": int(r.get("clicks", 0)),
                "impressions": int(r.get("impressions", 0)),
                "ctr_pct": round(float(r.get("ctr", 0)) * 100.0, 2),
                "position": round(float(r.get("position", 0)), 2),
            }

        cur_totals = _totals(start_date, end_date)
        prev_totals = _totals(prev_start.isoformat(), prev_end.isoformat())

        top_queries_raw = self.query_search_analytics(
            site_url, start_date=start_date, end_date=end_date, dimensions=["query"], row_limit=200
        )
        top_queries = [
            {
                "query": str((r.get("keys") or [""])[0]),
                "clicks": int(r.get("clicks", 0)),
                "impressions": int(r.get("impressions", 0)),
                "ctr_pct": round(float(r.get("ctr", 0)) * 100.0, 2),
                "position": round(float(r.get("position", 0)), 2),
            }
            for r in top_queries_raw
        ]

        striking_distance = sorted(
            [q for q in top_queries if 4.0 <= q["position"] <= 20.0 and q["impressions"] >= 20],
            key=lambda x: x["impressions"],
            reverse=True,
        )[:25]

        top_pages_raw = self.query_search_analytics(
            site_url, start_date=start_date, end_date=end_date, dimensions=["page"], row_limit=100
        )
        top_pages = [
            {
                "page": str((r.get("keys") or [""])[0]),
                "clicks": int(r.get("clicks", 0)),
                "impressions": int(r.get("impressions", 0)),
                "ctr_pct": round(float(r.get("ctr", 0)) * 100.0, 2),
                "position": round(float(r.get("position", 0)), 2),
            }
            for r in top_pages_raw
        ]

        hub_exact_url = f"https://open-neuromorphic.org{hub_prefix}"
        hub_queries_raw = self.query_search_analytics(
            site_url,
            start_date=start_date,
            end_date=end_date,
            dimensions=["query"],
            row_limit=50,
            dimension_filter_groups=[
                {"filters": [{"dimension": "page", "operator": "equals", "expression": hub_exact_url}]}
            ],
        )
        hub_queries = [
            {
                "query": str((r.get("keys") or [""])[0]),
                "clicks": int(r.get("clicks", 0)),
                "impressions": int(r.get("impressions", 0)),
                "ctr_pct": round(float(r.get("ctr", 0)) * 100.0, 2),
                "position": round(float(r.get("position", 0)), 2),
            }
            for r in hub_queries_raw
        ]

        head_term = self.analyze_cannibalization(site_url, keyword="neuromorphic computing", days=days)
        sitemaps = self.list_sitemaps(site_url)

        generative_ai: dict[str, Any] | None = None
        if end_date >= "2026-05-18":
            ai_start = max(start_date, "2026-05-18")
            try:
                ai_rows = self.query_search_analytics(
                    site_url, start_date=ai_start, end_date=end_date, dimensions=[], row_limit=1, scope="generativeAi"
                )
                ai_pages_raw = self.query_search_analytics(
                    site_url,
                    start_date=ai_start,
                    end_date=end_date,
                    dimensions=["page"],
                    row_limit=15,
                    scope="generativeAi",
                )
                ai_row = ai_rows[0] if ai_rows else {}
                ai_clicks = int(ai_row.get("clicks", 0))
                ai_impr = int(ai_row.get("impressions", 0))
                generative_ai = {
                    "date_range": {"start_date": ai_start, "end_date": end_date},
                    "clicks": ai_clicks,
                    "impressions": ai_impr,
                    "ctr_pct": round(float(ai_row.get("ctr", 0)) * 100.0, 2),
                    "click_share_pct": (
                        round((ai_clicks / cur_totals["clicks"]) * 100.0, 1) if cur_totals["clicks"] else 0.0
                    ),
                    "impression_share_pct": (
                        round((ai_impr / cur_totals["impressions"]) * 100.0, 1) if cur_totals["impressions"] else 0.0
                    ),
                    "top_pages": [
                        {
                            "page": str((r.get("keys") or [""])[0]),
                            "clicks": int(r.get("clicks", 0)),
                            "impressions": int(r.get("impressions", 0)),
                            "ctr_pct": round(float(r.get("ctr", 0)) * 100.0, 2),
                        }
                        for r in ai_pages_raw
                    ],
                }
            except GoogleMetricsError as exc:
                generative_ai = {"error": str(exc)}

        return {
            "site_url": site_url,
            "date_range": {"start_date": start_date, "end_date": end_date, "days": days},
            "previous_range": {"start_date": prev_start.isoformat(), "end_date": prev_end.isoformat()},
            "totals": cur_totals,
            "previous_totals": prev_totals,
            "deltas_pct": {
                "clicks": _pct_delta(cur_totals["clicks"], prev_totals["clicks"]),
                "impressions": _pct_delta(cur_totals["impressions"], prev_totals["impressions"]),
            },
            "generative_ai": generative_ai,
            "hub_page": {
                "url": hub_exact_url,
                "summary": next((p for p in top_pages if p["page"] == hub_exact_url), None),
                "top_queries": hub_queries[:25],
            },
            "head_term_cannibalization": head_term,
            "top_queries": top_queries[:30],
            "top_pages": top_pages[:30],
            "striking_distance_queries": striking_distance,
            "sitemaps": [
                {
                    "path": sm.get("path"),
                    "last_submitted": sm.get("lastSubmitted"),
                    "is_pending": sm.get("isPending"),
                    "warnings": int(sm.get("warnings", 0) or 0),
                    "errors": int(sm.get("errors", 0) or 0),
                }
                for sm in sitemaps
            ],
        }

    def summarize_gsc_annual(
        self,
        site_url: str,
        *,
        start_date: str,
        end_date: str,
        csv_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Collects max-available GSC history (up to ~16m), YoY overlap delta, and hub audit."""
        max_start = (date.fromisoformat(end_date) - timedelta(days=540)).isoformat()
        daily_rows = self.query_search_analytics(
            site_url,
            start_date=max_start,
            end_date=end_date,
            dimensions=["date"],
            row_limit=1000,
        )
        daily_rows.sort(key=lambda r: str((r.get("keys") or [""])[0]))
        earliest_date = str((daily_rows[0].get("keys") or [""])[0]) if daily_rows else None
        latest_date = str((daily_rows[-1].get("keys") or [""])[0]) if daily_rows else None

        by_ym: dict[str, dict[str, Any]] = {}
        for row in daily_rows:
            d_str = str((row.get("keys") or [""])[0])
            if len(d_str) < 7:
                continue
            ym = d_str[:7]
            bucket = by_ym.setdefault(ym, {"clicks": 0, "impressions": 0, "pos_w": 0.0})
            impr = int(row.get("impressions", 0) or 0)
            bucket["clicks"] += int(row.get("clicks", 0) or 0)
            bucket["impressions"] += impr
            bucket["pos_w"] += float(row.get("position", 0) or 0) * impr

        monthly = [
            {
                "month": ym,
                "clicks": b["clicks"],
                "impressions": b["impressions"],
                "ctr_pct": round((b["clicks"] / b["impressions"]) * 100.0, 2) if b["impressions"] else 0.0,
                "avg_position": round(b["pos_w"] / b["impressions"], 2) if b["impressions"] else 0.0,
            }
            for ym, b in sorted(by_ym.items())
        ]

        def _agg_window(s_d: str, e_d: str) -> dict[str, Any]:
            clicks = 0
            impr = 0
            pos_w = 0.0
            days_count = 0
            for row in daily_rows:
                d_str = str((row.get("keys") or [""])[0])
                if s_d <= d_str <= e_d:
                    days_count += 1
                    row_impr = int(row.get("impressions", 0) or 0)
                    clicks += int(row.get("clicks", 0) or 0)
                    impr += row_impr
                    pos_w += float(row.get("position", 0) or 0) * row_impr
            return {
                "start_date": s_d,
                "end_date": e_d,
                "days_present": days_count,
                "clicks": clicks,
                "impressions": impr,
                "ctr_pct": round((clicks / impr) * 100.0, 2) if impr else 0.0,
                "avg_position": round(pos_w / impr, 2) if impr else 0.0,
            }

        primary_totals = _agg_window(start_date, end_date)

        # Compute true YoY overlap window based on earliest available GSC date.
        yoy_overlap: dict[str, Any] | None = None
        if earliest_date and latest_date:
            e_dt = date.fromisoformat(latest_date)
            ov_prev_start = date.fromisoformat(earliest_date)
            try:
                ov_cur_start = ov_prev_start.replace(year=ov_prev_start.year + 1)
            except ValueError:
                ov_cur_start = ov_prev_start.replace(year=ov_prev_start.year + 1, day=28)
            if ov_cur_start <= e_dt:
                try:
                    ov_prev_end = e_dt.replace(year=e_dt.year - 1)
                except ValueError:
                    ov_prev_end = e_dt.replace(year=e_dt.year - 1, day=28)
                cur_ov = _agg_window(ov_cur_start.isoformat(), e_dt.isoformat())
                prev_ov = _agg_window(ov_prev_start.isoformat(), ov_prev_end.isoformat())
                yoy_overlap = {
                    "current": cur_ov,
                    "previous": prev_ov,
                    "deltas_pct": {
                        "clicks": _pct_delta(cur_ov["clicks"], prev_ov["clicks"]),
                        "impressions": _pct_delta(cur_ov["impressions"], prev_ov["impressions"]),
                        "ctr_pct": round(cur_ov["ctr_pct"] - prev_ov["ctr_pct"], 2),
                        "avg_position_delta": round(cur_ov["avg_position"] - prev_ov["avg_position"], 2),
                    },
                }

        top_queries_raw = self.query_search_analytics(
            site_url, start_date=start_date, end_date=end_date, dimensions=["query"], row_limit=100
        )
        top_queries = [
            {
                "query": str((r.get("keys") or [""])[0]),
                "clicks": int(r.get("clicks", 0) or 0),
                "impressions": int(r.get("impressions", 0) or 0),
                "ctr_pct": round(float(r.get("ctr", 0) or 0) * 100.0, 2),
                "position": round(float(r.get("position", 0) or 0), 2),
            }
            for r in top_queries_raw
        ]
        striking_distance = sorted(
            [q for q in top_queries if 4.0 <= q["position"] <= 20.0 and q["impressions"] >= 50],
            key=lambda x: x["impressions"],
            reverse=True,
        )[:20]

        hub_url = f"https://open-neuromorphic.org{config.ANALYTICS_HUB_PATH_PREFIX}"
        hub_rows = self.query_search_analytics(
            site_url,
            start_date=start_date,
            end_date=end_date,
            dimensions=["page"],
            row_limit=10,
            dimension_filter_groups=[
                {"filters": [{"dimension": "page", "operator": "equals", "expression": hub_url}]}
            ],
        )
        hub_summary = None
        if hub_rows:
            hr = hub_rows[0]
            hub_summary = {
                "url": hub_url,
                "clicks": int(hr.get("clicks", 0) or 0),
                "impressions": int(hr.get("impressions", 0) or 0),
                "ctr_pct": round(float(hr.get("ctr", 0) or 0) * 100.0, 2),
                "position": round(float(hr.get("position", 0) or 0), 2),
            }

        cannibalization_days = min(365, max(28, (date.fromisoformat(end_date) - date.fromisoformat(start_date)).days + 1))
        cannibalization = self.analyze_cannibalization(
            site_url, keyword="neuromorphic computing", days=min(90, cannibalization_days)
        )

        out: dict[str, Any] = {
            "site_url": site_url,
            "available_range": {"earliest_date": earliest_date, "latest_date": latest_date, "total_days": len(daily_rows)},
            "primary_totals": primary_totals,
            "yoy_overlap": yoy_overlap,
            "monthly": monthly,
            "hub_page": hub_summary,
            "head_term_cannibalization_90d": cannibalization,
            "top_queries": top_queries[:25],
            "striking_distance_queries": striking_distance,
        }
        links_csv = parse_gsc_links_csv(csv_dir)
        if links_csv:
            out["links_csv_import"] = links_csv
        return out


# ---------------------------------------------------------------------------
# Google Analytics 4 Data & Funnel Client (Pure Read-Only)
# ---------------------------------------------------------------------------


def _page_path_filter(match_type: str, value: str) -> dict[str, Any]:
    return {
        "andGroup": {
            "expressions": [
                {"funnelEventFilter": {"eventName": "page_view"}},
                {
                    "funnelFieldFilter": {
                        "fieldName": "unifiedPagePathScreen",
                        "stringFilter": {"matchType": match_type, "value": value},
                    }
                },
            ]
        }
    }


def _build_onm_funnel_presets() -> dict[str, dict[str, Any]]:
    """Pre-built ONM conversion/navigation funnels runnable with pure read-only analytics.readonly."""
    return {
        "hub_to_guides": {
            "description": "Users landing on /neuromorphic-computing/ -> Hardware/Software/Ecosystem -> Outbound/Community action",
            "isOpenFunnel": False,
            "steps": [
                {
                    "name": "Viewed /neuromorphic-computing/ Hub",
                    "filterExpression": _page_path_filter("EXACT", "/neuromorphic-computing/"),
                },
                {
                    "name": "Explored Hardware, Software, or Ecosystem",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/hardware"),
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/software"),
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/organizations"),
                                _page_path_filter("BEGINS_WITH", "/ecosystem/directory"),
                            ]
                        }
                    },
                },
                {
                    "name": "Clicked Outbound Link or Visited Getting Involved",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                {"funnelEventFilter": {"eventName": "click"}},
                                _page_path_filter("BEGINS_WITH", "/getting-involved"),
                            ]
                        }
                    },
                },
            ],
        },
        "guides_to_community": {
            "description": "Users entering via Hardware/Software Guides -> Exploring Hub/Community -> Outbound action",
            "isOpenFunnel": False,
            "steps": [
                {
                    "name": "Viewed Hardware or Software Guide",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/hardware"),
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/software"),
                            ]
                        }
                    },
                },
                {
                    "name": "Navigated to Hub, Getting Involved, or Supporters",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                _page_path_filter("EXACT", "/neuromorphic-computing/"),
                                _page_path_filter("BEGINS_WITH", "/getting-involved"),
                                _page_path_filter("BEGINS_WITH", "/supporters"),
                            ]
                        }
                    },
                },
                {
                    "name": "Outbound Click (Discord / GitHub / Partner)",
                    "filterExpression": {"funnelEventFilter": {"eventName": "click"}},
                },
            ],
        },
        "research_landscape_journey": {
            "description": "Readers of Research Landscape pillar -> Hub or Guides",
            "isOpenFunnel": False,
            "steps": [
                {
                    "name": "Viewed Research Landscape Article",
                    "filterExpression": _page_path_filter("CONTAINS", "research-landscape-neuromorphic-science"),
                },
                {
                    "name": "Visited Hub, Hardware, or Software Guides",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                _page_path_filter("EXACT", "/neuromorphic-computing/"),
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/hardware"),
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/software"),
                            ]
                        }
                    },
                },
            ],
        },
        "software_discovery": {
            "description": "Software Index or Category -> Software Tool Detail (excl. Hacking Hours) -> Outbound click or Community/Hub",
            "isOpenFunnel": False,
            "steps": [
                {
                    "name": "Viewed Software Index or Category",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                _page_path_filter("EXACT", "/neuromorphic-computing/software/"),
                                _page_path_filter("EXACT", "/neuromorphic-computing/software/snn-frameworks/"),
                                _page_path_filter("EXACT", "/neuromorphic-computing/software/data-tools/"),
                                _page_path_filter("EXACT", "/neuromorphic-computing/software/simulators/"),
                                _page_path_filter("EXACT", "/neuromorphic-computing/software/compilers/"),
                                _page_path_filter("EXACT", "/neuromorphic-computing/software/benchmarks/"),
                                _page_path_filter("EXACT", "/neuromorphic-computing/software/fpga-implementations/"),
                            ]
                        }
                    },
                },
                {
                    "name": "Viewed Software Tool Detail",
                    "filterExpression": {
                        "andGroup": {
                            "expressions": [
                                _page_path_filter("BEGINS_WITH", "/neuromorphic-computing/software/"),
                                {"notExpression": _page_path_filter("CONTAINS", "/hacking-hours")},
                                {"notExpression": _page_path_filter("EXACT", "/neuromorphic-computing/software/")},
                                {"notExpression": _page_path_filter("EXACT", "/neuromorphic-computing/software/snn-frameworks/")},
                                {"notExpression": _page_path_filter("EXACT", "/neuromorphic-computing/software/data-tools/")},
                                {"notExpression": _page_path_filter("EXACT", "/neuromorphic-computing/software/simulators/")},
                                {"notExpression": _page_path_filter("EXACT", "/neuromorphic-computing/software/compilers/")},
                                {"notExpression": _page_path_filter("EXACT", "/neuromorphic-computing/software/benchmarks/")},
                                {"notExpression": _page_path_filter("EXACT", "/neuromorphic-computing/software/fpga-implementations/")},
                            ]
                        }
                    },
                },
                {
                    "name": "Outbound Click or Hub / Community",
                    "filterExpression": {
                        "orGroup": {
                            "expressions": [
                                {"funnelEventFilter": {"eventName": "click"}},
                                {"funnelEventFilter": {"eventName": "ecosystem_outbound_click"}},
                                _page_path_filter("BEGINS_WITH", "/getting-involved"),
                                _page_path_filter("EXACT", "/neuromorphic-computing/"),
                            ]
                        }
                    },
                },
            ],
        },
    }


ONM_FUNNEL_PRESETS = _build_onm_funnel_presets()


def _parse_ga4_report_rows(resp: dict[str, Any]) -> list[dict[str, Any]]:
    dim_headers = [h.get("name", "") for h in (resp.get("dimensionHeaders") or [])]
    met_headers = [h.get("name", "") for h in (resp.get("metricHeaders") or [])]
    out: list[dict[str, Any]] = []
    for row in resp.get("rows") or []:
        item: dict[str, Any] = {}
        for idx, d in enumerate(row.get("dimensionValues") or []):
            if idx < len(dim_headers):
                item[dim_headers[idx]] = d.get("value", "")
        for idx, m in enumerate(row.get("metricValues") or []):
            if idx < len(met_headers):
                raw_val = m.get("value", "0")
                try:
                    num = float(raw_val)
                    item[met_headers[idx]] = int(num) if num.is_integer() else round(num, 4)
                except (TypeError, ValueError):
                    item[met_headers[idx]] = raw_val
        out.append(item)
    return out


class GA4DataClient:
    """Read-only client for GA4 Data API v1beta reports and v1alpha funnel reports."""

    def __init__(self, session: Any):
        self.session = session

    @staticmethod
    def _norm_property(property_id: str) -> str:
        clean = str(property_id).strip()
        if clean.startswith("properties/"):
            return clean
        return f"properties/{clean}"

    def run_report(
        self,
        property_id: str,
        *,
        start_date: str,
        end_date: str,
        dimensions: list[str] | None = None,
        metrics: list[str],
        dimension_filter: dict[str, Any] | None = None,
        order_bys: list[dict[str, Any]] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        prop = self._norm_property(property_id)
        body: dict[str, Any] = {
            "dateRanges": [{"startDate": start_date, "endDate": end_date}],
            "metrics": [{"name": m} for m in metrics],
            "limit": limit,
        }
        if dimensions:
            body["dimensions"] = [{"name": d} for d in dimensions]
        if dimension_filter:
            body["dimensionFilter"] = dimension_filter
        if order_bys:
            body["orderBys"] = order_bys
        data = _request_json(self.session, "POST", f"{GA4_DATA_V1BETA}/{prop}:runReport", json_body=body)
        return _parse_ga4_report_rows(data)

    def run_funnel_report(
        self,
        property_id: str,
        *,
        start_date: str,
        end_date: str,
        steps: list[dict[str, Any]],
        is_open_funnel: bool = False,
    ) -> dict[str, Any]:
        prop = self._norm_property(property_id)
        body = {
            "dateRanges": [{"startDate": start_date, "endDate": end_date}],
            "funnel": {
                "isOpenFunnel": bool(is_open_funnel),
                "steps": steps,
            },
        }
        data = _request_json(self.session, "POST", f"{GA4_DATA_V1ALPHA}/{prop}:runFunnelReport", json_body=body)
        table = data.get("funnelTable") or {}
        parsed_steps = _parse_ga4_report_rows(table)
        return {
            "date_range": {"start_date": start_date, "end_date": end_date},
            "is_open_funnel": bool(is_open_funnel),
            "steps": parsed_steps,
        }

    def summarize_ga4_snapshot(
        self,
        property_id: str,
        *,
        days: int = 28,
        hub_path_prefix: str | None = None,
        run_funnels: bool = True,
    ) -> dict[str, Any]:
        hub_prefix = hub_path_prefix or config.ANALYTICS_HUB_PATH_PREFIX
        start_date, end_date = _date_window(days, end_offset_days=1)

        totals_rows = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            metrics=[
                "activeUsers",
                "sessions",
                "engagedSessions",
                "engagementRate",
                "averageSessionDuration",
                "screenPageViews",
                "eventCount",
            ],
            limit=1,
        )
        totals = totals_rows[0] if totals_rows else {}

        channels = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["sessionDefaultChannelGroup"],
            metrics=["sessions", "activeUsers", "engagedSessions", "engagementRate"],
            order_bys=[{"metric": {"metricName": "sessions"}, "desc": True}],
            limit=15,
        )

        referrers = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["sessionSource"],
            metrics=["sessions", "activeUsers", "engagedSessions"],
            dimension_filter={
                "filter": {
                    "fieldName": "sessionDefaultChannelGroup",
                    "stringFilter": {"matchType": "EXACT", "value": "Referral"},
                }
            },
            order_bys=[{"metric": {"metricName": "sessions"}, "desc": True}],
            limit=30,
        )

        landing_pages = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["landingPagePlusQueryString"],
            metrics=["sessions", "activeUsers", "engagedSessions", "engagementRate", "averageSessionDuration"],
            order_bys=[{"metric": {"metricName": "sessions"}, "desc": True}],
            limit=30,
        )

        hub_rows = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["pagePath"],
            metrics=["screenPageViews", "activeUsers", "sessions", "engagementRate", "averageSessionDuration"],
            dimension_filter={
                "filter": {
                    "fieldName": "pagePath",
                    "stringFilter": {"matchType": "EXACT", "value": hub_prefix},
                }
            },
            limit=5,
        )

        top_events = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["eventName"],
            metrics=["eventCount", "totalUsers"],
            order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
            limit=20,
        )

        site_search_summary = self.query_site_searches(property_id, days=days, limit=30)
        custom_events_summary = self.query_surface_and_video_events(property_id, days=days, limit=30)

        funnels: dict[str, Any] = {}
        if run_funnels:
            for name, spec in ONM_FUNNEL_PRESETS.items():
                try:
                    funnels[name] = self.run_funnel_report(
                        property_id,
                        start_date=start_date,
                        end_date=end_date,
                        steps=spec["steps"],
                        is_open_funnel=bool(spec.get("isOpenFunnel", False)),
                    )
                    funnels[name]["description"] = spec["description"]
                except GoogleMetricsError as exc:
                    funnels[name] = {"error": str(exc), "description": spec["description"]}

        return {
            "property_id": self._norm_property(property_id),
            "date_range": {"start_date": start_date, "end_date": end_date, "days": days},
            "totals": totals,
            "hub_page": hub_rows[0] if hub_rows else None,
            "channels": channels,
            "top_referral_sources": referrers,
            "top_landing_pages": landing_pages,
            "top_events": top_events,
            "top_site_searches": site_search_summary["top_searches"],
            "zero_result_site_searches": site_search_summary["zero_result_searches"],
            "ecosystem_surface_clicks": custom_events_summary["ecosystem_surface_clicks"],
            "ecosystem_project_clicks": custom_events_summary["ecosystem_project_clicks"],
            "video_starts": custom_events_summary["video_starts"],
            "funnels": funnels,
        }

    def query_surface_and_video_events(
        self,
        property_id: str,
        *,
        days: int = 28,
        limit: int = 50,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        """Query `ecosystem_outbound_click` (surface/project_slug) and `video_start` (video_id) events."""
        if not start_date or not end_date:
            start_date, end_date = _date_window(days, end_offset_days=1)

        surface_clicks: list[dict[str, Any]] = []
        project_clicks: list[dict[str, Any]] = []
        video_starts: list[dict[str, Any]] = []

        try:
            raw_surfaces = self.run_report(
                property_id,
                start_date=start_date,
                end_date=end_date,
                dimensions=["customEvent:surface"],
                metrics=["eventCount", "totalUsers"],
                dimension_filter={
                    "filter": {
                        "fieldName": "eventName",
                        "stringFilter": {"matchType": "EXACT", "value": "ecosystem_outbound_click"},
                    }
                },
                order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
                limit=limit,
            )
            surface_clicks = [
                {
                    "surface": str(r.get("customEvent:surface") or ""),
                    "clicks": int(r.get("eventCount", 0) or 0),
                    "users": int(r.get("totalUsers", 0) or 0),
                }
                for r in raw_surfaces
                if str(r.get("customEvent:surface") or "").strip() not in {"", "(not set)"}
            ]
        except GoogleMetricsError:
            surface_clicks = []

        try:
            raw_projects = self.run_report(
                property_id,
                start_date=start_date,
                end_date=end_date,
                dimensions=["customEvent:project_slug", "customEvent:surface"],
                metrics=["eventCount", "totalUsers"],
                dimension_filter={
                    "filter": {
                        "fieldName": "eventName",
                        "stringFilter": {"matchType": "EXACT", "value": "ecosystem_outbound_click"},
                    }
                },
                order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
                limit=limit,
            )
            project_clicks = [
                {
                    "project_slug": str(r.get("customEvent:project_slug") or ""),
                    "surface": str(r.get("customEvent:surface") or ""),
                    "clicks": int(r.get("eventCount", 0) or 0),
                    "users": int(r.get("totalUsers", 0) or 0),
                }
                for r in raw_projects
                if str(r.get("customEvent:project_slug") or "").strip() not in {"", "(not set)"}
            ]
        except GoogleMetricsError:
            project_clicks = []

        try:
            raw_videos = self.run_report(
                property_id,
                start_date=start_date,
                end_date=end_date,
                dimensions=["customEvent:video_id"],
                metrics=["eventCount", "totalUsers"],
                dimension_filter={
                    "filter": {
                        "fieldName": "eventName",
                        "stringFilter": {"matchType": "EXACT", "value": "video_start"},
                    }
                },
                order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
                limit=limit,
            )
            video_starts = [
                {
                    "video_id": str(r.get("customEvent:video_id") or ""),
                    "starts": int(r.get("eventCount", 0) or 0),
                    "users": int(r.get("totalUsers", 0) or 0),
                }
                for r in raw_videos
                if str(r.get("customEvent:video_id") or "").strip() not in {"", "(not set)"}
            ]
        except GoogleMetricsError:
            video_starts = []

        return {
            "property_id": self._norm_property(property_id),
            "date_range": {"start_date": start_date, "end_date": end_date, "days": days},
            "ecosystem_surface_clicks": surface_clicks,
            "ecosystem_project_clicks": project_clicks,
            "video_starts": video_starts,
        }

    def query_site_searches(
        self,
        property_id: str,
        *,
        days: int = 28,
        limit: int = 50,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        """Return top on-site search terms (and zero-result gaps once custom dimension is registered)."""
        if not start_date or not end_date:
            start_date, end_date = _date_window(days, end_offset_days=1)
        raw_terms = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["searchTerm"],
            metrics=["eventCount", "totalUsers"],
            dimension_filter={
                "filter": {
                    "fieldName": "eventName",
                    "stringFilter": {"matchType": "EXACT", "value": "search"},
                }
            },
            order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
            limit=limit,
        )
        top_searches = [
            row for row in raw_terms
            if str(row.get("searchTerm") or "").strip() not in {"", "(not set)"}
        ]

        zero_result_searches: list[dict[str, Any]] = []
        try:
            raw_zero = self.run_report(
                property_id,
                start_date=start_date,
                end_date=end_date,
                dimensions=["searchTerm"],
                metrics=["eventCount", "totalUsers"],
                dimension_filter={
                    "andGroup": {
                        "expressions": [
                            {
                                "filter": {
                                    "fieldName": "eventName",
                                    "stringFilter": {"matchType": "EXACT", "value": "search"},
                                }
                            },
                            {
                                "filter": {
                                    "fieldName": "customEvent:zero_results",
                                    "stringFilter": {"matchType": "EXACT", "value": "true"},
                                }
                            },
                        ]
                    }
                },
                order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
                limit=limit,
            )
            zero_result_searches = [
                row for row in raw_zero
                if str(row.get("searchTerm") or "").strip() not in {"", "(not set)"}
            ]
        except GoogleMetricsError:
            # Gracefully degrade before the `zero_results` custom dimension is registered in GA4.
            zero_result_searches = []

        return {
            "property_id": self._norm_property(property_id),
            "date_range": {"start_date": start_date, "end_date": end_date, "days": days},
            "top_searches": top_searches,
            "zero_result_searches": zero_result_searches,
        }

    def query_section_breakdown(
        self,
        property_id: str,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        days: int = 28,
        top_pages_limit: int = 25,
    ) -> dict[str, Any]:
        """Aggregate pageviews, engaged sessions, and engagement hours by canonical ONM section."""
        if not start_date or not end_date:
            start_date, end_date = _date_window(days, end_offset_days=1)
        pages_raw = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["pagePath"],
            metrics=["screenPageViews", "activeUsers", "engagedSessions", "userEngagementDuration"],
            order_bys=[{"metric": {"metricName": "userEngagementDuration"}, "desc": True}],
            limit=500,
        )
        sec_agg: dict[str, dict[str, Any]] = {}
        top_pages: list[dict[str, Any]] = []
        for r in pages_raw:
            pp = str(r.get("pagePath") or "")
            views = int(r.get("screenPageViews", 0) or 0)
            users = int(r.get("activeUsers", 0) or 0)
            eng_sess = int(r.get("engagedSessions", 0) or 0)
            dur_s = float(r.get("userEngagementDuration", 0) or 0)
            sec = classify_page_section(pp)
            b = sec_agg.setdefault(sec, {"views": 0, "engaged_sessions": 0, "duration_s": 0.0, "pages": 0})
            b["views"] += views
            b["engaged_sessions"] += eng_sess
            b["duration_s"] += dur_s
            b["pages"] += 1
            if len(top_pages) < top_pages_limit:
                top_pages.append({
                    "page_path": pp,
                    "section": sec,
                    "views": views,
                    "active_users": users,
                    "engaged_sessions": eng_sess,
                    "engagement_hours": round(dur_s / 3600.0, 2),
                    "avg_seconds_per_user": round(dur_s / max(1, users), 1),
                })

        sections = [
            {
                "section": sec,
                "distinct_pages": b["pages"],
                "views": b["views"],
                "engaged_sessions": b["engaged_sessions"],
                "engagement_hours": round(b["duration_s"] / 3600.0, 2),
            }
            for sec, b in sorted(sec_agg.items(), key=lambda kv: kv[1]["duration_s"], reverse=True)
        ]
        return {
            "property_id": self._norm_property(property_id),
            "date_range": {"start_date": start_date, "end_date": end_date, "days": days},
            "sections": sections,
            "top_pages_by_reading_hours": top_pages,
        }

    def summarize_ga4_annual(
        self,
        property_id: str,
        *,
        start_date: str,
        end_date: str,
        prev_start_date: str,
        prev_end_date: str,
        compare_years: list[int] | None = None,
        data_retention: dict[str, Any] | None = None,
        include_recent_funnel_sample: bool = True,
    ) -> dict[str, Any]:
        """
        Multi-year / YoY GA4 annual analytics using strictly `v1beta:runReport`
        (which retains 37+ months of aggregated history), plus bot-anomaly segmentation,
        AI Assistant referrals, categorized outbound routing, and Mission Board `/issues`
        attribution.

        IMPORTANT: Never queries newly created derived event names (`discord_invite_click`,
        `github_onm_click`, `hub_neuromorphic_view`) for retroactive historical totals —
        always filters raw Enhanced Measurement `click` and `page_view`.
        """
        def _enrich_totals(row: dict[str, Any]) -> dict[str, Any]:
            users = int(row.get("activeUsers", 0) or 0)
            sess = int(row.get("sessions", 0) or 0)
            eng_sess = int(row.get("engagedSessions", 0) or 0)
            views = int(row.get("screenPageViews", 0) or 0)
            dur_s = float(row.get("userEngagementDuration", 0) or 0)
            return {
                "active_users": users,
                "sessions": sess,
                "engaged_sessions": eng_sess,
                "engagement_rate_pct": round((eng_sess / sess) * 100.0, 2) if sess else 0.0,
                "screen_page_views": views,
                "pages_per_session": round(views / sess, 2) if sess else 0.0,
                "engagement_seconds": round(dur_s, 1),
                "engagement_hours": round(dur_s / 3600.0, 2),
                "avg_seconds_per_session": round(dur_s / sess, 1) if sess else 0.0,
                "avg_seconds_per_engaged_session": round(dur_s / eng_sess, 1) if eng_sess else 0.0,
            }

        core_metrics = [
            "activeUsers",
            "sessions",
            "engagedSessions",
            "engagementRate",
            "screenPageViews",
            "userEngagementDuration",
        ]

        # 1. Multi-year monthly history (from 2024-01-01 to end_date)
        hist_start = f"{min(compare_years or [2024])}-01-01"
        monthly_raw = self.run_report(
            property_id,
            start_date=hist_start,
            end_date=end_date,
            dimensions=["yearMonth"],
            metrics=core_metrics,
            order_bys=[{"dimension": {"dimensionName": "yearMonth"}, "desc": False}],
            limit=120,
        )
        monthly = []
        for r in monthly_raw:
            ym = str(r.get("yearMonth") or "")
            item = {"year_month": ym}
            item.update(_enrich_totals(r))
            monthly.append(item)

        # 2. Yearly comparison table
        yearly: dict[str, dict[str, Any]] = {}
        for yr in (compare_years or [2024, 2025, 2026]):
            ys = f"{yr}-01-01"
            ye = min(f"{yr}-12-31", end_date)
            if ys > ye:
                continue
            rows = self.run_report(property_id, start_date=ys, end_date=ye, metrics=core_metrics, limit=1)
            entry = _enrich_totals(rows[0] if rows else {})
            entry["start_date"] = ys
            entry["end_date"] = ye
            yearly[str(yr)] = entry

        # 3. Primary vs Previous window totals
        cur_rows = self.run_report(property_id, start_date=start_date, end_date=end_date, metrics=core_metrics, limit=1)
        prev_rows = self.run_report(property_id, start_date=prev_start_date, end_date=prev_end_date, metrics=core_metrics, limit=1)
        cur_tot = _enrich_totals(cur_rows[0] if cur_rows else {})
        prev_tot = _enrich_totals(prev_rows[0] if prev_rows else {})

        # 4. Geo practitioner breakdown + bot-anomaly detection
        geo_raw = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["country"],
            metrics=["activeUsers", "sessions", "engagedSessions", "userEngagementDuration"],
            order_bys=[{"metric": {"metricName": "activeUsers"}, "desc": True}],
            limit=100,
        )
        flagged_countries: list[dict[str, Any]] = []
        verified_countries: list[dict[str, Any]] = []
        bot_sessions = 0
        bot_users = 0
        bot_eng_sess = 0
        bot_dur_s = 0.0
        for r in geo_raw:
            country = str(r.get("country") or "(not set)")
            users = int(r.get("activeUsers", 0) or 0)
            sess = int(r.get("sessions", 0) or 0)
            eng_sess = int(r.get("engagedSessions", 0) or 0)
            dur_s = float(r.get("userEngagementDuration", 0) or 0)
            eng_rate = (eng_sess / sess) if sess else 0.0
            avg_s = (dur_s / sess) if sess else 0.0
            is_anomaly = sess >= 200 and (eng_rate < 0.10 or avg_s < 5.0)
            row_out = {
                "country": country,
                "active_users": users,
                "sessions": sess,
                "engaged_sessions": eng_sess,
                "engagement_rate_pct": round(eng_rate * 100.0, 2),
                "engagement_hours": round(dur_s / 3600.0, 2),
                "avg_seconds_per_session": round(avg_s, 1),
                "flagged_bot_anomaly": is_anomaly,
            }
            if is_anomaly:
                flagged_countries.append(row_out)
                bot_sessions += sess
                bot_users += users
                bot_eng_sess += eng_sess
                bot_dur_s += dur_s
            else:
                verified_countries.append(row_out)

        verified_countries.sort(key=lambda x: (x["engagement_hours"], x["engaged_sessions"]), reverse=True)

        adj_sess = max(0, cur_tot["sessions"] - bot_sessions)
        adj_users = max(0, cur_tot["active_users"] - bot_users)
        adj_eng_sess = max(0, cur_tot["engaged_sessions"] - bot_eng_sess)
        adj_dur_s = max(0.0, cur_tot["engagement_seconds"] - bot_dur_s)
        bot_adjusted_totals = {
            "active_users_approx": adj_users,
            "sessions": adj_sess,
            "engaged_sessions": adj_eng_sess,
            "engagement_rate_pct": round((adj_eng_sess / adj_sess) * 100.0, 2) if adj_sess else 0.0,
            "engagement_hours": round(adj_dur_s / 3600.0, 2),
            "avg_seconds_per_session": round(adj_dur_s / adj_sess, 1) if adj_sess else 0.0,
            "excluded_flagged_countries": [c["country"] for c in flagged_countries],
            "excluded_sessions": bot_sessions,
        }

        # 5. Channels YoY
        def _fetch_channels(s_d: str, e_d: str) -> list[dict[str, Any]]:
            rows = self.run_report(
                property_id,
                start_date=s_d,
                end_date=e_d,
                dimensions=["sessionDefaultChannelGroup"],
                metrics=["sessions", "engagedSessions", "userEngagementDuration"],
                order_bys=[{"metric": {"metricName": "sessions"}, "desc": True}],
                limit=15,
            )
            return [
                {
                    "channel": str(r.get("sessionDefaultChannelGroup") or ""),
                    "sessions": int(r.get("sessions", 0) or 0),
                    "engaged_sessions": int(r.get("engagedSessions", 0) or 0),
                    "engagement_rate_pct": round(
                        (int(r.get("engagedSessions", 0) or 0) / max(1, int(r.get("sessions", 0) or 0))) * 100.0, 1
                    ),
                    "engagement_hours": round(float(r.get("userEngagementDuration", 0) or 0) / 3600.0, 2),
                }
                for r in rows
            ]

        channels_cur = _fetch_channels(start_date, end_date)
        channels_prev = _fetch_channels(prev_start_date, prev_end_date)

        # 6. AI Assistant referral sources (GEO signal)
        src_rows = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["sessionSource", "sessionDefaultChannelGroup"],
            metrics=["sessions", "engagedSessions", "userEngagementDuration"],
            order_bys=[{"metric": {"metricName": "sessions"}, "desc": True}],
            limit=250,
        )
        ai_agg: dict[str, dict[str, Any]] = {}
        referral_sources: list[dict[str, Any]] = []
        for r in src_rows:
            src = str(r.get("sessionSource") or "")
            ch = str(r.get("sessionDefaultChannelGroup") or "")
            sess = int(r.get("sessions", 0) or 0)
            eng_sess = int(r.get("engagedSessions", 0) or 0)
            dur_s = float(r.get("userEngagementDuration", 0) or 0)
            if ch == "AI Assistant" or _AI_SOURCE_RE.search(src):
                key = src.strip().lower()
                b = ai_agg.setdefault(key, {"source": key, "sessions": 0, "engaged_sessions": 0, "dur_s": 0.0})
                b["sessions"] += sess
                b["engaged_sessions"] += eng_sess
                b["dur_s"] += dur_s
            elif ch == "Referral":
                referral_sources.append({
                    "source": src,
                    "channel": ch,
                    "sessions": sess,
                    "engaged_sessions": eng_sess,
                    "engagement_rate_pct": round((eng_sess / sess) * 100.0, 1) if sess else 0.0,
                    "engagement_hours": round(dur_s / 3600.0, 2),
                    "avg_seconds_per_session": round(dur_s / sess, 1) if sess else 0.0,
                })
        ai_sources = [
            {
                "source": b["source"],
                "channel": "AI Assistant",
                "sessions": b["sessions"],
                "engaged_sessions": b["engaged_sessions"],
                "engagement_rate_pct": round((b["engaged_sessions"] / b["sessions"]) * 100.0, 1) if b["sessions"] else 0.0,
                "engagement_hours": round(b["dur_s"] / 3600.0, 2),
                "avg_seconds_per_session": round(b["dur_s"] / b["sessions"], 1) if b["sessions"] else 0.0,
            }
            for b in sorted(ai_agg.values(), key=lambda x: x["sessions"], reverse=True)
        ]

        # 7. Section rollups & Top 25 pages by reading hours
        sec_report = self.query_section_breakdown(
            property_id,
            start_date=start_date,
            end_date=end_date,
            top_pages_limit=25,
        )
        sections = sec_report["sections"]
        top_pages = sec_report["top_pages_by_reading_hours"]

        # 8. Categorized outbound clicks (raw `click` event!) YoY
        def _fetch_outbound_domains(s_d: str, e_d: str, engaged_sessions_total: int) -> dict[str, Any]:
            rows = self.run_report(
                property_id,
                start_date=s_d,
                end_date=e_d,
                dimensions=["linkDomain"],
                metrics=["eventCount", "totalUsers"],
                dimension_filter={
                    "filter": {"fieldName": "eventName", "stringFilter": {"matchType": "EXACT", "value": "click"}}
                },
                order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
                limit=250,
            )
            tot_clicks = 0
            buckets: dict[str, dict[str, int]] = {}
            domains_list: list[dict[str, Any]] = []
            for r in rows:
                dom = str(r.get("linkDomain") or "")
                cnt = int(r.get("eventCount", 0) or 0)
                users = int(r.get("totalUsers", 0) or 0)
                cat = classify_outbound_link(dom)
                tot_clicks += cnt
                bk = buckets.setdefault(cat, {"clicks": 0, "domains": 0})
                bk["clicks"] += cnt
                bk["domains"] += 1
                domains_list.append({"domain": dom, "category": cat, "clicks": cnt, "users": users})
            return {
                "total_clicks": tot_clicks,
                "distinct_domains": len(rows),
                "clicks_per_1k_engaged_sessions": round((tot_clicks / max(1, engaged_sessions_total)) * 1000.0, 1),
                "by_category": buckets,
                "top_domains": domains_list[:40],
            }

        outbound_cur = _fetch_outbound_domains(start_date, end_date, cur_tot["engaged_sessions"])
        outbound_prev = _fetch_outbound_domains(prev_start_date, prev_end_date, prev_tot["engaged_sessions"])

        # 9. GitHub outbound split + `/issues` & `/pull` Mission Board routing (raw `click`)
        def _fetch_github_issues_clicks(s_d: str, e_d: str) -> dict[str, Any]:
            rows = self.run_report(
                property_id,
                start_date=s_d,
                end_date=e_d,
                dimensions=["pagePath", "linkUrl"],
                metrics=["eventCount", "totalUsers"],
                dimension_filter={
                    "andGroup": {
                        "expressions": [
                            {"filter": {"fieldName": "eventName", "stringFilter": {"matchType": "EXACT", "value": "click"}}},
                            {"filter": {"fieldName": "linkUrl", "stringFilter": {"matchType": "CONTAINS", "value": "github.com"}}},
                            {"filter": {"fieldName": "linkUrl", "stringFilter": {"matchType": "CONTAINS", "value": "/issues"}}},
                        ]
                    }
                },
                order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
                limit=250,
            )
            tot_clicks = 0
            by_surface: dict[str, int] = {}
            by_repo: dict[str, int] = {}
            items: list[dict[str, Any]] = []
            for r in rows:
                pp = str(r.get("pagePath") or "")
                url = str(r.get("linkUrl") or "")
                cnt = int(r.get("eventCount", 0) or 0)
                users = int(r.get("totalUsers", 0) or 0)
                surface = classify_issue_surface(pp)
                tot_clicks += cnt
                by_surface[surface] = by_surface.get(surface, 0) + cnt
                m_repo = re.search(r"github\.com/([^/?#]+/[^/?#]+)", url, re.IGNORECASE)
                if m_repo:
                    repo_key = m_repo.group(1)
                    by_repo[repo_key] = by_repo.get(repo_key, 0) + cnt
                items.append({
                    "page_path": pp,
                    "surface": surface,
                    "link_url": url,
                    "clicks": cnt,
                    "users": users,
                })
            # Separate exact unique users via aggregate query
            agg_rows = self.run_report(
                property_id,
                start_date=s_d,
                end_date=e_d,
                metrics=["eventCount", "totalUsers"],
                dimension_filter={
                    "andGroup": {
                        "expressions": [
                            {"filter": {"fieldName": "eventName", "stringFilter": {"matchType": "EXACT", "value": "click"}}},
                            {"filter": {"fieldName": "linkUrl", "stringFilter": {"matchType": "CONTAINS", "value": "github.com"}}},
                            {"filter": {"fieldName": "linkUrl", "stringFilter": {"matchType": "CONTAINS", "value": "/issues"}}},
                        ]
                    }
                },
                limit=1,
            )
            agg_users = int(agg_rows[0].get("totalUsers", 0) or 0) if agg_rows else 0
            agg_clicks = int(agg_rows[0].get("eventCount", 0) or 0) if agg_rows else tot_clicks
            return {
                "total_clicks": agg_clicks,
                "unique_users": agg_users,
                "by_surface": dict(sorted(by_surface.items(), key=lambda kv: kv[1], reverse=True)),
                "top_repos": [
                    {"repo": k, "clicks": v}
                    for k, v in sorted(by_repo.items(), key=lambda kv: kv[1], reverse=True)[:20]
                ],
                "items": items,
            }

        gh_issues_cur = _fetch_github_issues_clicks(start_date, end_date)
        gh_issues_prev = _fetch_github_issues_clicks(prev_start_date, prev_end_date)

        # Carve GitHub /issues clicks out of generic `github_ecosystem_repo` bucket so tables avoid double counting.
        for out_obj, iss_obj in ((outbound_cur, gh_issues_cur), (outbound_prev, gh_issues_prev)):
            iss_clicks = int(iss_obj.get("total_clicks", 0) or 0)
            if iss_clicks > 0 and "github_ecosystem_repo" in out_obj["by_category"]:
                repo_bk = out_obj["by_category"]["github_ecosystem_repo"]
                carved = min(iss_clicks, repo_bk["clicks"])
                repo_bk["clicks"] = max(0, repo_bk["clicks"] - carved)
                out_obj["by_category"]["github_issues"] = {"clicks": carved, "domains": 1}

        # Discord invites YoY (raw `click` where linkDomain contains discord)
        def _fetch_discord_clicks(s_d: str, e_d: str) -> dict[str, int]:
            rows = self.run_report(
                property_id,
                start_date=s_d,
                end_date=e_d,
                metrics=["eventCount", "totalUsers"],
                dimension_filter={
                    "andGroup": {
                        "expressions": [
                            {"filter": {"fieldName": "eventName", "stringFilter": {"matchType": "EXACT", "value": "click"}}},
                            {"filter": {"fieldName": "linkDomain", "stringFilter": {"matchType": "CONTAINS", "value": "discord"}}},
                        ]
                    }
                },
                limit=1,
            )
            if not rows:
                return {"clicks": 0, "users": 0}
            return {
                "clicks": int(rows[0].get("eventCount", 0) or 0),
                "users": int(rows[0].get("totalUsers", 0) or 0),
            }

        # Mission Board page metrics YoY
        def _fetch_page_metrics(s_d: str, e_d: str, exact_path: str) -> dict[str, Any]:
            rows = self.run_report(
                property_id,
                start_date=s_d,
                end_date=e_d,
                metrics=["screenPageViews", "activeUsers", "engagedSessions", "userEngagementDuration"],
                dimension_filter={
                    "filter": {"fieldName": "pagePath", "stringFilter": {"matchType": "EXACT", "value": exact_path}}
                },
                limit=1,
            )
            if not rows:
                return {"views": 0, "users": 0, "engaged_sessions": 0, "engagement_hours": 0.0}
            r = rows[0]
            return {
                "views": int(r.get("screenPageViews", 0) or 0),
                "users": int(r.get("activeUsers", 0) or 0),
                "engaged_sessions": int(r.get("engagedSessions", 0) or 0),
                "engagement_hours": round(float(r.get("userEngagementDuration", 0) or 0) / 3600.0, 2),
            }

        mb_path = "/getting-involved/solving-neuromorphic-computings-key-challenges/"
        mb_cur = _fetch_page_metrics(start_date, end_date, mb_path)
        mb_prev = _fetch_page_metrics(prev_start_date, prev_end_date, mb_path)
        discord_cur = _fetch_discord_clicks(start_date, end_date)
        discord_prev = _fetch_discord_clicks(prev_start_date, prev_end_date)

        # 10. All GitHub outbound clicks (top 30 repo/page pairs)
        gh_all_rows = self.run_report(
            property_id,
            start_date=start_date,
            end_date=end_date,
            dimensions=["pagePath", "linkUrl"],
            metrics=["eventCount", "totalUsers"],
            dimension_filter={
                "andGroup": {
                    "expressions": [
                        {"filter": {"fieldName": "eventName", "stringFilter": {"matchType": "EXACT", "value": "click"}}},
                        {"filter": {"fieldName": "linkUrl", "stringFilter": {"matchType": "CONTAINS", "value": "github.com"}}},
                    ]
                }
            },
            order_bys=[{"metric": {"metricName": "eventCount"}, "desc": True}],
            limit=30,
        )

        # 11. On-site search terms & zero-results for the exact report window
        site_searches = self.query_site_searches(
            property_id, start_date=start_date, end_date=end_date, limit=30
        )

        # 11b. Custom-dimension attributed outbound clicks & embedded video starts (2027+)
        custom_events = self.query_surface_and_video_events(
            property_id, start_date=start_date, end_date=end_date, limit=30
        )

        # 12. Optional recent 56-day behavioral funnel sample (labeled clearly!)
        recent_funnel_sample: dict[str, Any] = {}
        if include_recent_funnel_sample:
            f_start = (date.fromisoformat(end_date) - timedelta(days=55)).isoformat()
            for fname in ("hub_to_guides", "guides_to_community"):
                spec = ONM_FUNNEL_PRESETS.get(fname)
                if not spec:
                    continue
                try:
                    recent_funnel_sample[fname] = self.run_funnel_report(
                        property_id,
                        start_date=f_start,
                        end_date=end_date,
                        steps=spec["steps"],
                        is_open_funnel=bool(spec.get("isOpenFunnel", False)),
                    )
                except GoogleMetricsError as exc:
                    recent_funnel_sample[fname] = {"error": str(exc)}

        return {
            "property_id": self._norm_property(property_id),
            "date_range": {"start_date": start_date, "end_date": end_date},
            "previous_range": {"start_date": prev_start_date, "end_date": prev_end_date},
            "data_retention": data_retention or {},
            "yearly_totals": yearly,
            "primary_totals": cur_tot,
            "previous_totals": prev_tot,
            "deltas_pct": {
                "active_users": _pct_delta(cur_tot["active_users"], prev_tot["active_users"]),
                "sessions": _pct_delta(cur_tot["sessions"], prev_tot["sessions"]),
                "engaged_sessions": _pct_delta(cur_tot["engaged_sessions"], prev_tot["engaged_sessions"]),
                "screen_page_views": _pct_delta(cur_tot["screen_page_views"], prev_tot["screen_page_views"]),
                "engagement_hours": _pct_delta(cur_tot["engagement_hours"], prev_tot["engagement_hours"]),
            },
            "bot_adjusted_totals": bot_adjusted_totals,
            "monthly": monthly,
            "geo_verified_countries": verified_countries[:20],
            "geo_flagged_anomalies": flagged_countries,
            "channels_current": channels_cur,
            "channels_previous": channels_prev,
            "ai_assistant_sources": ai_sources[:20],
            "top_referral_sources": referral_sources[:30],
            "sections": sections,
            "top_pages_by_reading_hours": top_pages,
            "outbound_current": outbound_cur,
            "outbound_previous": outbound_prev,
            "mission_board_page": {
                "path": mb_path,
                "current": mb_cur,
                "previous": mb_prev,
                "deltas_pct": {
                    "views": _pct_delta(mb_cur["views"], mb_prev["views"]),
                    "users": _pct_delta(mb_cur["users"], mb_prev["users"]),
                    "engagement_hours": _pct_delta(mb_cur["engagement_hours"], mb_prev["engagement_hours"]),
                },
            },
            "github_issues_routing": {
                "current": gh_issues_cur,
                "previous": gh_issues_prev,
                "deltas_pct": {
                    "clicks": _pct_delta(gh_issues_cur["total_clicks"], gh_issues_prev["total_clicks"]),
                    "users": _pct_delta(gh_issues_cur["unique_users"], gh_issues_prev["unique_users"]),
                },
            },
            "github_top_outbound_links": gh_all_rows,
            "discord_invite_clicks": {
                "current": discord_cur,
                "previous": discord_prev,
                "deltas_pct": {
                    "clicks": _pct_delta(discord_cur["clicks"], discord_prev["clicks"]),
                    "users": _pct_delta(discord_cur["users"], discord_prev["users"]),
                },
            },
            "site_searches": {
                "top_searches": site_searches["top_searches"][:20],
                "zero_result_searches": site_searches["zero_result_searches"][:20],
            },
            "ecosystem_surface_clicks": custom_events["ecosystem_surface_clicks"][:25],
            "ecosystem_project_clicks": custom_events["ecosystem_project_clicks"][:25],
            "video_starts": custom_events["video_starts"][:25],
            "recent_56d_funnel_sample": recent_funnel_sample,
        }


# ---------------------------------------------------------------------------
# Google Analytics 4 Admin Client (Read Discovery + Gated Dry-Run Writes)
# ---------------------------------------------------------------------------

STANDARD_ONM_EVENT_RULES: list[dict[str, Any]] = [
    {
        "destinationEvent": "discord_invite_click",
        "sourceCopyParameters": True,
        "eventConditions": [
            {"field": "event_name", "comparisonType": "EQUALS", "value": "click"},
            {"field": "link_url", "comparisonType": "CONTAINS", "value": "discord.gg"},
        ],
    },
    {
        "destinationEvent": "github_onm_click",
        "sourceCopyParameters": True,
        "eventConditions": [
            {"field": "event_name", "comparisonType": "EQUALS", "value": "click"},
            {"field": "link_url", "comparisonType": "CONTAINS", "value": "github.com/open-neuromorphic"},
        ],
    },
    {
        "destinationEvent": "hub_neuromorphic_view",
        "sourceCopyParameters": True,
        "eventConditions": [
            {"field": "event_name", "comparisonType": "EQUALS", "value": "page_view"},
            {"field": "page_location", "comparisonType": "CONTAINS", "value": "/neuromorphic-computing/"},
        ],
    },
]

STANDARD_ONM_KEY_EVENTS: list[dict[str, Any]] = [
    {"eventName": "discord_invite_click", "countingMethod": "ONCE_PER_SESSION"},
    {"eventName": "github_onm_click", "countingMethod": "ONCE_PER_SESSION"},
]

STANDARD_ONM_CUSTOM_DIMENSIONS: list[dict[str, Any]] = [
    {
        "parameterName": "search_category",
        "displayName": "Search Category",
        "description": "Active facet category filter in the ONM site search modal",
        "scope": "EVENT",
    },
    {
        "parameterName": "zero_results",
        "displayName": "Search Zero Results",
        "description": "Whether an ONM site search returned zero results (true/false)",
        "scope": "EVENT",
    },
    {
        "parameterName": "surface",
        "displayName": "Outbound Tracking Surface",
        "description": "ONM page surface or component where an ecosystem_outbound_click occurred (data-track-surface)",
        "scope": "EVENT",
    },
    {
        "parameterName": "project_slug",
        "displayName": "Ecosystem Project Slug",
        "description": "Target ecosystem project/software/hardware slug on ecosystem_outbound_click (data-track-project)",
        "scope": "EVENT",
    },
    {
        "parameterName": "video_id",
        "displayName": "Video ID",
        "description": "YouTube video ID started via lite-youtube embed (video_start event)",
        "scope": "EVENT",
    },
]


class GA4AdminClient:
    """GA4 Admin client supporting read-only property discovery and strictly gated workflow writes."""

    def __init__(self, session: Any, *, allow_write: bool = False):
        self.session = session
        self.allow_write = allow_write

    @staticmethod
    def _norm_property(property_id: str) -> str:
        clean = str(property_id).strip()
        return clean if clean.startswith("properties/") else f"properties/{clean}"

    def list_account_summaries(self) -> list[dict[str, Any]]:
        data = _request_json(self.session, "GET", f"{GA4_ADMIN_V1BETA}/accountSummaries")
        return list(data.get("accountSummaries") or [])

    def list_data_streams(self, property_id: str) -> list[dict[str, Any]]:
        prop = self._norm_property(property_id)
        data = _request_json(self.session, "GET", f"{GA4_ADMIN_V1BETA}/{prop}/dataStreams")
        return list(data.get("dataStreams") or [])

    def find_property_by_measurement_id(self, measurement_id: str) -> dict[str, Any] | None:
        target = measurement_id.strip().upper()
        for acct in self.list_account_summaries():
            for psum in acct.get("propertySummaries") or []:
                prop = str(psum.get("property") or "")
                if not prop:
                    continue
                for stream in self.list_data_streams(prop):
                    web = stream.get("webStreamData") or {}
                    mid = str(web.get("measurementId") or "").strip().upper()
                    if mid == target:
                        return {
                            "account": acct.get("displayName"),
                            "property": prop,
                            "property_id": prop.split("/")[-1],
                            "property_display_name": psum.get("displayName"),
                            "data_stream": stream.get("name"),
                            "measurement_id": mid,
                            "default_uri": web.get("defaultUri"),
                        }
        return None

    def list_key_events(self, property_id: str) -> list[dict[str, Any]]:
        prop = self._norm_property(property_id)
        data = _request_json(self.session, "GET", f"{GA4_ADMIN_V1BETA}/{prop}/keyEvents")
        return list(data.get("keyEvents") or [])

    def list_custom_dimensions(self, property_id: str) -> list[dict[str, Any]]:
        prop = self._norm_property(property_id)
        data = _request_json(self.session, "GET", f"{GA4_ADMIN_V1BETA}/{prop}/customDimensions")
        return list(data.get("customDimensions") or [])

    def list_event_create_rules(self, data_stream_name: str) -> list[dict[str, Any]]:
        data = _request_json(self.session, "GET", f"{GA4_ADMIN_V1ALPHA}/{data_stream_name}/eventCreateRules")
        return list(data.get("eventCreateRules") or [])

    def get_data_retention_settings(self, property_id: str) -> dict[str, Any]:
        prop = self._norm_property(property_id)
        return _request_json(self.session, "GET", f"{GA4_ADMIN_V1BETA}/{prop}/dataRetentionSettings")

    def plan_onm_workflows(self, property_id: str, data_stream_name: str) -> dict[str, Any]:
        """Inspect live GA4 config and return an idempotent diff plan before mutating anything."""
        existing_rules = self.list_event_create_rules(data_stream_name)
        existing_rule_names = {str(r.get("destinationEvent") or "") for r in existing_rules}
        existing_key_events = self.list_key_events(property_id)
        existing_ke_names = {str(k.get("eventName") or "") for k in existing_key_events}
        existing_dims = self.list_custom_dimensions(property_id)
        existing_dim_params = {str(d.get("parameterName") or "") for d in existing_dims}

        rules_to_create = [r for r in STANDARD_ONM_EVENT_RULES if r["destinationEvent"] not in existing_rule_names]
        rules_existing = [r["destinationEvent"] for r in STANDARD_ONM_EVENT_RULES if r["destinationEvent"] in existing_rule_names]

        ke_to_create = [k for k in STANDARD_ONM_KEY_EVENTS if k["eventName"] not in existing_ke_names]
        ke_existing = [k["eventName"] for k in STANDARD_ONM_KEY_EVENTS if k["eventName"] in existing_ke_names]

        dims_to_create = [d for d in STANDARD_ONM_CUSTOM_DIMENSIONS if d["parameterName"] not in existing_dim_params]
        dims_existing = [d["parameterName"] for d in STANDARD_ONM_CUSTOM_DIMENSIONS if d["parameterName"] in existing_dim_params]

        return {
            "property": self._norm_property(property_id),
            "data_stream": data_stream_name,
            "event_create_rules": {"already_exists": rules_existing, "to_create": rules_to_create},
            "key_events": {"already_exists": ke_existing, "to_create": ke_to_create},
            "custom_dimensions": {"already_exists": dims_existing, "to_create": dims_to_create},
        }

    def apply_onm_workflows(self, property_id: str, data_stream_name: str, *, dry_run: bool = True) -> dict[str, Any]:
        plan = self.plan_onm_workflows(property_id, data_stream_name)
        if dry_run:
            return {
                "dry_run": True,
                "plan": plan,
                "created": {"event_create_rules": [], "key_events": [], "custom_dimensions": []},
            }
        if not self.allow_write:
            raise GoogleMetricsError(
                "Applying GA4 workflows requires write credentials (`allow_write=True` with `analytics.edit` scope)."
            )

        prop = self._norm_property(property_id)
        created_rules: list[str] = []
        created_ke: list[str] = []
        created_dims: list[str] = []

        for rule in plan["event_create_rules"]["to_create"]:
            _request_json(
                self.session,
                "POST",
                f"{GA4_ADMIN_V1ALPHA}/{data_stream_name}/eventCreateRules",
                json_body=rule,
            )
            created_rules.append(rule["destinationEvent"])

        for ke in plan["key_events"]["to_create"]:
            _request_json(
                self.session,
                "POST",
                f"{GA4_ADMIN_V1BETA}/{prop}/keyEvents",
                json_body=ke,
            )
            created_ke.append(ke["eventName"])

        for dim in plan["custom_dimensions"]["to_create"]:
            _request_json(
                self.session,
                "POST",
                f"{GA4_ADMIN_V1BETA}/{prop}/customDimensions",
                json_body=dim,
            )
            created_dims.append(dim["parameterName"])

        return {
            "dry_run": False,
            "plan": plan,
            "created": {
                "event_create_rules": created_rules,
                "key_events": created_ke,
                "custom_dimensions": created_dims,
            },
        }
