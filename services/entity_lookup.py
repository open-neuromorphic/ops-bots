import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
import config
from models.meta import load_entity_glossary, EntityEntry

_recorded_unmapped_cache: set[str] = set()
_recorded_cache_dir: str | None = None


def _get_glossary():
    """Loads a fresh copy of the glossary to ensure immediate application of human updates."""
    return load_entity_glossary(Path(config.META_DIR) / "entity_glossary.json")


def normalize_entity(name: str) -> str:
    """Normalizes spacing, punctuation, hyphens, and @ symbols for robust matching."""
    if not name:
        return ""
    try:
        name = str(name).lower()
        name = name.strip("@.,;:!?\"'()[]{}<> \t\n\r")
        name = name.replace("_", " ").replace("-", " ")
        return re.sub(r'\s+', ' ', name).strip()
    except Exception:
        return str(name).lower().strip()


def _record_unmapped(raw_name: str, source_platform: str) -> None:
    global _recorded_unmapped_cache, _recorded_cache_dir

    default_cache = str(Path(os.path.expanduser(config.settings.LIBRARY_BASE_DIR)) / "cache")
    if os.getenv("PYTEST_CURRENT_TEST") and os.path.abspath(config.CACHE_DIR) == os.path.abspath(default_cache):
        return

    if _recorded_cache_dir != config.CACHE_DIR:
        _recorded_unmapped_cache = set()
        _recorded_cache_dir = config.CACHE_DIR

    mem_key = f"{source_platform}:{raw_name}"
    if mem_key in _recorded_unmapped_cache:
        return
    _recorded_unmapped_cache.add(mem_key)

    try:
        cache_dir = Path(config.CACHE_DIR)
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / "unmapped_entities.json"
        raw = path.read_text(encoding="utf-8").strip() if path.exists() else ""
        data = json.loads(raw) if raw else {}
        entry = data.get(raw_name, {"platforms": [], "count": 0})
        if source_platform not in entry["platforms"]:
            entry["platforms"].append(source_platform)
        entry["count"] = int(entry.get("count", 0)) + 1
        entry["last_seen"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        data[raw_name] = entry
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


def get_unmapped_entities() -> dict[str, dict]:
    path = Path(config.CACHE_DIR) / "unmapped_entities.json"
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8").strip()
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def _resolve_any(raw_name: str, source_platform: str = "unknown") -> str:
    """Core resolution logic checking all glossary aliases and enforcing canonical substitution."""
    if not raw_name or raw_name.lower() in ("unknown", "ghost"):
        return "[UNMAPPED: ghost]"

    glossary = _get_glossary()
    norm_raw = normalize_entity(raw_name)

    for key, data in glossary.items():
        if isinstance(data, EntityEntry):
            all_aliases = []
            if data.canonical_name: all_aliases.append(data.canonical_name)
            if data.github_username: all_aliases.append(data.github_username)
            all_aliases.extend(data.discord_handles)
            all_aliases.extend(data.fathom_names)
            all_aliases.extend(data.transcript_aliases)
            all_aliases.extend(data.misheard_as)
            all_aliases.append(key)

            norm_aliases = [normalize_entity(a) for a in all_aliases if a]

            if norm_raw in norm_aliases:
                if data.canonical_name:
                    return data.canonical_name
                return key.replace("_", " ").title()

    _record_unmapped(raw_name, source_platform)
    return f"[UNMAPPED: {raw_name}]"


def get_github_handle_for_discord(discord_handle: str) -> str | None:
    """Looks up a user's GitHub username based on their known Discord handle."""
    glossary = _get_glossary()
    norm_handle = normalize_entity(discord_handle)

    for key, data in glossary.items():
        if isinstance(data, EntityEntry):
            norm_handles = [normalize_entity(h) for h in data.discord_handles]
            if norm_handle in norm_handles:
                return data.github_username

    return None


def resolve_github_author(github_username: str) -> str:
    """Resolves a GitHub username to a canonical name, flagging unmapped entities."""
    return _resolve_any(github_username, source_platform="github")


def resolve_discord_author(discord_handle: str) -> str:
    """Resolves a Discord handle to a canonical name, flagging unmapped entities."""
    return _resolve_any(discord_handle, source_platform="discord")


def resolve_git_author(name_or_email: str) -> str:
    """Resolves raw git commit authors (names or emails) against canonical properties."""
    return _resolve_any(name_or_email, source_platform="git")
