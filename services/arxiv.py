import asyncio
import logging
import urllib.parse
import re
from typing import List, Optional
from bs4 import BeautifulSoup
import config
from services.http import get_session

logger = logging.getLogger(__name__)

_RESTRICTIVE_LICENSE_RE = re.compile(
    r"(?:^|[^a-z0-9])(nc|nd|by-nc|by-nd|nc-sa|nc-nd|noncommercial|noderivs?|non-commercial|no-deriv|nonexclusive|all-rights-reserved)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_PERMISSIVE_LICENSE_RE = re.compile(
    r"(creativecommons\.org/licenses/by(?:-sa)?(?:/|$)|creativecommons\.org/publicdomain|publicdomain/zero|\bpublic[\s-]*domain\b|\bcc0\b|\bcc[\s-]*by(?:-sa)?\b|\bmit\b|\bapache\b)",
    re.IGNORECASE,
)


def clean_latex(text: str) -> str:
    """Cleans LaTeX math syntax and sub/superscripts commonly found in arXiv paper titles."""
    if not text:
        return ""

    text = text.replace(r"\$", "__ESCAPED_DOLLAR__")

    replacements = {
        r"\times": "×",
        r"\mu": "μ",
        r"\alpha": "α",
        r"\beta": "β",
        r"\gamma": "γ",
        r"\delta": "δ",
        r"\epsilon": "ε",
        r"\theta": "θ",
        r"\sigma": "σ",
        r"\omega": "ω",
        r"\sim": "~",
        r"\approx": "≈",
        r"\le": "≤",
        r"\leq": "≤",
        r"\ge": "≥",
        r"\geq": "≥",
        r"\pm": "±",
        r"\neq": "≠",
        r"\to": "→",
        r"\rightarrow": "→",
    }
    for k, v in replacements.items():
        text = text.replace(k, v)

    sub_map = str.maketrans("0123456789+-=()aeoxhklmnpst", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₒₓₕₖₗₘₙₚₛₜ")
    sup_map = str.maketrans("0123456789+-=()ni", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ")

    text = re.sub(r'_\{([^}]+)\}', lambda m: m.group(1).translate(sub_map), text)
    text = re.sub(r'\^\{([^}]+)\}', lambda m: m.group(1).translate(sup_map), text)
    text = re.sub(r'_([0-9a-zA-Z])', lambda m: m.group(1).translate(sub_map), text)
    text = re.sub(r'\^([0-9a-zA-Z])', lambda m: m.group(1).translate(sup_map), text)

    text = text.replace("$", "")
    text = text.replace("__ESCAPED_DOLLAR__", "$")

    return re.sub(r'\s+', ' ', text).strip()


async def fetch_arxiv_feed(query: str = None, id_list: str = None, max_results: int = 25) -> List[dict]:
    """Hits the arXiv API and parses the Atom XML to return raw paper metadata dictionaries."""
    session = await get_session()

    safe_max_results = min(max_results, 100)

    if id_list:
        url = f"{config.ARXIV_BASE_URL}?id_list={id_list}"
    else:
        encoded_query = urllib.parse.quote(query)
        url = f"{config.ARXIV_BASE_URL}?search_query={encoded_query}&{config.ARXIV_CURRENT_FLAGS}&max_results={safe_max_results}"

    xml_data = None

    for attempt in range(3):
        try:
            async with session.get(url) as resp:
                if resp.status == 429:
                    wait_time = 3 * (attempt + 1)
                    logger.warning(f"ArXiv API 429 Too Many Requests. Retrying in {wait_time}s...")
                    await asyncio.sleep(wait_time)
                    continue
                resp.raise_for_status()
                xml_data = await resp.text()
                break
        except Exception as e:
            if attempt == 2:
                logger.error(f"Error fetching arXiv feed: {e}")
                return []
            await asyncio.sleep(2)

    if not xml_data:
        return []

    try:
        soup = BeautifulSoup(xml_data, "xml")
        entries = soup.find_all("entry")

        results = []
        for entry in entries:
            arxiv_url = entry.find("id").text.strip() if entry.find("id") else ""

            raw_id = arxiv_url.split("/abs/")[-1] if "/abs/" in arxiv_url else arxiv_url
            arxiv_id = raw_id.split("v")[0]

            pdf_link = entry.find("link", title="pdf")
            pdf_url = pdf_link["href"] if pdf_link else None

            authors = [author.find("name").text.strip() for author in entry.find_all("author")]
            raw_title = entry.find("title").text.strip().replace("\n", " ")

            results.append({
                "arxiv_id": arxiv_id,
                "title": clean_latex(raw_title),
                "summary": entry.find("summary").text.strip().replace("\n", " "),
                "authors": authors,
                "published_date": entry.find("published").text.strip(),
                "url": arxiv_url,
                "pdf_url": pdf_url
            })
        return results
    except Exception as e:
        logger.error(f"Error parsing arXiv feed XML: {e}")
        return []


async def scrape_paper_license(arxiv_id: str) -> Optional[str]:
    """Scrapes the abstract page HTML to find the license URI."""
    session = await get_session()
    url = f"https://arxiv.org/abs/{arxiv_id}"

    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                return None
            html_data = await resp.text()

        soup = BeautifulSoup(html_data, "lxml")

        license_tag = soup.find("a", rel="license")
        if license_tag and license_tag.get("href"):
            return license_tag["href"]

        license_div = soup.find("div", class_="license") or soup.find("div", class_="abs-license")
        if license_div:
            a_tag = license_div.find("a")
            if a_tag and a_tag.get("href"):
                return a_tag["href"]

        return "unknown"
    except Exception as e:
        logger.warning(f"Failed to scrape license for {arxiv_id}: {e}")
        return None


def verify_open_license(license_uri: str) -> bool:
    """Returns True if the license is CC or Public Domain (includes NC/ND for Discord discussion)."""
    if not license_uri:
        return False
    uri_lower = license_uri.lower()
    return "creativecommons.org" in uri_lower or "publicdomain" in uri_lower


def is_permissive_open_license(license_uri: Optional[str], license_display: Optional[str] = None) -> bool:
    """Returns True only for permissive open licenses (CC BY, CC BY-SA, CC0/Public Domain, MIT, Apache), excluding NC/ND."""
    combined = " ".join(s.strip() for s in (license_uri or "", license_display or "") if s and s.strip())
    if not combined:
        return False
    if _RESTRICTIVE_LICENSE_RE.search(combined):
        return False
    return bool(_PERMISSIVE_LICENSE_RE.search(combined))


def format_license_uri(uri: str) -> str:
    """Converts a long license URL into a clean shortcode for Discord embeds."""
    if not uri or uri.lower() == "unknown":
        return "Unknown"

    uri_lower = uri.lower()

    if "creativecommons.org/licenses/" in uri_lower:
        try:
            code = uri_lower.split("licenses/")[1].split("/")[0]
            return f"CC {code.upper()}"
        except IndexError:
            return "Creative Commons"

    elif "publicdomain/zero" in uri_lower or "cc0" in uri_lower:
        return "CC0 (Public Domain)"

    elif "nonexclusive-distrib" in uri_lower:
        return "arXiv Non-Exclusive"

    return uri
