import asyncio
import json
import re
from pathlib import Path
import logging
from pydantic import BaseModel, Field
import config
from models.meta import atomic_write_text
from services.llm import route_with_retry, LLMRequest, TaskType
from context_engine.library_index import ContextLibrary
from utils.template import render_template

logger = logging.getLogger(__name__)

_CORRUPT_GUIDE_PATTERNS = (
    re.compile(r"do not include any extra text outside of the json", re.IGNORECASE),
    re.compile(r"^\s*wait\s*[-—]\s*no!", re.IGNORECASE),
    re.compile(r"^\s*(?:here is|here's)\s+the\s+json", re.IGNORECASE),
    re.compile(r"^\s*```json\b", re.IGNORECASE),
)


class GuideResponse(BaseModel):
    guide_context: str = Field(description="The dense, bulleted contextual guide in Markdown format.")


def validate_guide_content(text: str) -> tuple[bool, str]:
    """Validates generated or cached meta/guide_context.md against LLM leakage or malformed output."""
    if not isinstance(text, str):
        return False, "guide content is not a string"
    stripped = text.strip()
    if not stripped:
        return False, "guide content is empty"
    if stripped.startswith("{") and stripped.endswith("}"):
        return False, "guide content appears to be raw JSON rather than Markdown"
    for pat in _CORRUPT_GUIDE_PATTERNS:
        if pat.search(stripped):
            return False, f"guide content matched LLM meta-leakage pattern ({pat.pattern})"
    return True, "ok"


def _extract_guide_from_response(raw: str) -> str:
    """Parses GuideResponse JSON strictly (allowing a single fenced JSON block) and validates Markdown output."""
    candidate = (raw or "").strip()
    if candidate.startswith("```"):
        m = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", candidate)
        if m:
            candidate = m.group(1).strip()
    parsed = GuideResponse.model_validate_json(candidate)
    ok, reason = validate_guide_content(parsed.guide_context)
    if not ok:
        raise ValueError(f"Rejected invalid guide_context output: {reason}")
    return parsed.guide_context.strip() + "\n"


def _get_recent_transcript_entries(lib: ContextLibrary, limit: int = 6):
    combined = [
        e for e in (lib.query(source_type="ec_transcript") + lib.query(source_type="meeting_transcript"))
        if not e.excluded
    ]
    combined.sort(key=lambda e: e.date, reverse=True)
    return combined[:limit]


def is_guide_stale(lib: ContextLibrary | None = None) -> bool:
    """True if meta/guide_context.md is missing, corrupted, or older than glossary, ledger, or recent transcripts."""
    meta_dir = Path(config.META_DIR)
    guide_path = meta_dir / "guide_context.md"
    if not guide_path.exists() or guide_path.stat().st_size == 0:
        return True

    try:
        ok, _ = validate_guide_content(guide_path.read_text(encoding="utf-8", errors="ignore"))
        if not ok:
            return True
        guide_mtime = guide_path.stat().st_mtime
    except OSError:
        return True

    for meta_file in (meta_dir / "entity_glossary.json", meta_dir / "threads_ledger.json"):
        if meta_file.exists():
            try:
                if meta_file.stat().st_mtime > guide_mtime:
                    return True
            except OSError:
                return True

    lib = lib or ContextLibrary()
    for entry in _get_recent_transcript_entries(lib):
        if entry.source_path:
            source_p = Path(entry.source_path)
            if source_p.exists():
                try:
                    if source_p.stat().st_mtime > guide_mtime:
                        return True
                except OSError:
                    return True
    return False


async def build_guide_context(lib: ContextLibrary) -> Path:
    meta_dir = Path(config.META_DIR)
    meta_dir.mkdir(parents=True, exist_ok=True)

    standing_state = ""
    glossary_path = meta_dir / "entity_glossary.json"
    if glossary_path.exists():
        try:
            raw_glossary = await asyncio.to_thread(glossary_path.read_text, encoding="utf-8")
            data = json.loads(raw_glossary)
            standing_state += "--- ENTITY GLOSSARY ---\n" + json.dumps(data, indent=2) + "\n\n"
            logger.info(
                f"Loaded Glossary: {len(data.keys()) - 1} persons, {len(data.get('known_non_persons', {}))} non-persons."
            )
        except Exception as e:
            logger.warning(f"Failed to load glossary: {e}")

    ledger_path = meta_dir / "threads_ledger.json"
    if ledger_path.exists():
        try:
            raw_ledger = await asyncio.to_thread(ledger_path.read_text, encoding="utf-8")
            data = json.loads(raw_ledger)
            standing_state += "--- ACTIVE THREADS LEDGER ---\n" + json.dumps(data, indent=2) + "\n\n"
            logger.info(f"Loaded Threads Ledger: {len(data.keys())} active organizational threads.")
        except Exception as e:
            logger.warning(f"Failed to load threads ledger: {e}")

    recent_transcripts = _get_recent_transcript_entries(lib)

    sample_text = standing_state
    logger.info(f"Loading {len(recent_transcripts)} most recent EC/meeting transcripts for operational context...")
    for entry in recent_transcripts:
        source_p = Path(entry.source_path) if entry.source_path else None
        if source_p and source_p.exists():
            text = await asyncio.to_thread(source_p.read_text, encoding="utf-8")
            sample_text += f"Title: {entry.title} [{entry.source_type}]\nDate: {entry.date}\n{text[:3000]}\n\n"

    system_prompt = render_template("prompts/guide_generate.j2")

    logger.info(f"Prompt prepared ({len(sample_text)} characters). Calling LLM Backend...")
    req = LLMRequest(
        task_type=TaskType.STRONG.value,
        prompt=f"Analyze these recent meeting excerpts and state ledgers to extract the guide:\n\n{sample_text}",
        system=system_prompt,
        response_schema=GuideResponse.model_json_schema(),
    )

    response = await route_with_retry(req)

    try:
        final_content = _extract_guide_from_response(response.content)
    except Exception as e:
        logger.error(f"Rejected malformed GuideResponse without overwriting guide_context.md: {e}")
        raise ValueError(f"Failed to parse/validate GuideResponse: {e}") from e

    guide_path = meta_dir / "guide_context.md"
    await asyncio.to_thread(atomic_write_text, guide_path, final_content)
    return guide_path


async def ensure_guide_fresh(lib: ContextLibrary, force: bool = False) -> tuple[Path, bool]:
    guide_path = Path(config.META_DIR) / "guide_context.md"
    if not force and not await asyncio.to_thread(is_guide_stale, lib):
        return guide_path, False
    rebuilt_path = await build_guide_context(lib)
    return rebuilt_path, True


if __name__ == "__main__":
    lib_instance = ContextLibrary()
    path = asyncio.run(build_guide_context(lib_instance))
    print(f"✅ Guide context built and cached at {path}")
