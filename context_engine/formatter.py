import re

SECRET_PATTERNS = [
    (r"ghp_[a-zA-Z0-9]{36}", "[REDACTED GITHUB PAT]"),
    (r"github_pat_[a-zA-Z0-9_]{82}", "[REDACTED GITHUB FINE-GRAINED PAT]"),
    (r"[M|N|O][a-zA-Z0-9_-]{23,27}\.[a-zA-Z0-9_-]{6}\.[a-zA-Z0-9_-]{27,38}", "[REDACTED DISCORD TOKEN]"),
    (r"(?i)(api[_-]?key|secret|token)[\s:=]+['\"]?[a-zA-Z0-9_\-]{20,}['\"]?", "[REDACTED GENERIC SECRET]")
]

EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
ALLOWED_PUBLIC_EMAILS = {
    "open.neuromorphic@gmail.com",
    "contact@open-neuromorphic.org",
}


def scan_and_redact(content: str, redact_emails: bool = False) -> tuple[str, int]:
    total_redactions = 0
    for pattern, replacement in SECRET_PATTERNS:
        content, count = re.subn(pattern, replacement, content)
        total_redactions += count
    if redact_emails:
        def _repl_email(m: re.Match[str]) -> str:
            nonlocal total_redactions
            if m.group(0).lower() in ALLOWED_PUBLIC_EMAILS:
                return m.group(0)
            total_redactions += 1
            return "[REDACTED EMAIL]"
        content = EMAIL_RE.sub(_repl_email, content)
    return content, total_redactions

def normalize_crlf(content: str) -> str:
    """Normalizes CRLF to LF to prevent hidden token bloat."""
    if not content: return ""
    return content.replace("\r\n", "\n")

def escape_xml(text: str) -> str:
    """Escapes strings for placement within standard XML attribute definitions."""
    if not text: return ""
    text = text.replace("\r\n", "\n")
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

def cdata_wrap(text: str) -> str:
    """Safely encapsulates raw blocks inside an XML CDATA node."""
    if not text: return "<![CDATA[]]>"
    text = text.replace("\r\n", "\n")
    return f"<![CDATA[\n{text.replace(']]>', ']]&gt;')}\n]]>"

def strip_boilerplate(text: str) -> str:
    """Aggressively removes PR templates, HTML comments, and automated bot injections to save tokens."""
    if not text: return ""
    # Strip HTML comments entirely (removes hidden copilot prompts)
    text = re.sub(r'<!--.*?-->', '', text, flags=re.DOTALL)
    # Strip the standard PR template intro
    text = re.sub(r'# 📝 Pull Request Template.*?(?=## 📌)', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Strip repetitive checklist and empty screenshot sections
    text = re.sub(r'## ✅ Checklist.*?(?=## |\Z)', '', text, flags=re.DOTALL)
    text = re.sub(r'## 📸 Screenshots / Attachments \(if applicable\).*?(?=## |\Z)', '', text, flags=re.DOTALL)
    # Strip Copilot / Bot automated suffixes
    text = re.sub(r'<!-- START COPILOT CODING AGENT SUFFIX -->.*', '', text, flags=re.DOTALL)
    return text.strip()