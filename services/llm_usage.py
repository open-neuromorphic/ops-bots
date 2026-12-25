import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from models.requests import LLMUsageRecord

logger = logging.getLogger(__name__)
_usage_write_lock = threading.Lock()

# Standard USD pricing per 1M tokens (input, output). Thinking tokens are billed as output; Flex is 50% off.
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-4-carbon": (4.00, 20.00),
    "gemini-4-neon": (3.00, 15.00),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-helium": (1.50, 7.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.6-flash": (0.50, 3.00),
    "gemini-3.5-flash-lite": (0.30, 2.50),
}
FLEX_DISCOUNT_MULTIPLIER = 0.5

MODEL_QUALITY_BASE: dict[str, int] = {
    "bypass": 0,
    "unknown": 0,
    "llama.cpp": 10,
    "gemini-2.5-flash": 20,
    "gemini-3.5-flash-lite": 20,
    "gemini-3.5-flash": 25,
    "gemini-3.6-flash": 30,
    "gemini-3.8-flash": 40,
    "gemini-helium": 48,
    "gemini-4-hydrogen": 50,
    "gemini-4-neon": 60,
    "gemini-4-carbon": 70,
}
THINKING_QUALITY_BONUS: dict[str, int] = {
    "minimal": 0,
    "low": 1,
    "medium": 3,
    "high": 5,
    "xhigh": 6,
}

_GEMINI_MODEL_RE = re.compile(
    r"gemini\s*\(\s*([^,)\s]+)(?:\s*,\s*thinking=([a-zA-Z]+))?(?:\s*,\s*tier=([a-zA-Z]+))?\s*\)",
    re.IGNORECASE,
)


def parse_model_info(model_str: str | None) -> tuple[str, str | None, str]:
    """Parses legacy or current summary_model strings into (model_id, thinking_level, service_tier)."""
    if not model_str or not model_str.strip():
        return "unknown", None, "unknown"
    raw = model_str.strip()
    low = raw.lower()
    if low.startswith("bypass"):
        return "bypass", None, "bypass"
    if "llama.cpp" in low or low == "local":
        return "llama.cpp", None, "local"
    m = _GEMINI_MODEL_RE.search(raw)
    if m:
        model_id = m.group(1).strip().lower()
        thinking = m.group(2).strip().lower() if m.group(2) else None
        tier = m.group(3).strip().lower() if m.group(3) else "standard"
        return model_id, thinking, tier
    return low, None, "standard"


def model_quality_rank(model_id: str | None, thinking_level: str | None = None) -> int:
    mid = (model_id or "unknown").strip().lower()
    base = MODEL_QUALITY_BASE.get(mid)
    if base is None:
        for known, score in MODEL_QUALITY_BASE.items():
            if known not in ("unknown", "bypass") and mid.startswith(known):
                base = score
                break
        if base is None:
            base = 15 if mid.startswith("gemini") else 0
    if base == 0:
        return 0
    bonus = THINKING_QUALITY_BONUS.get((thinking_level or "").strip().lower(), 2 if mid.startswith("gemini") else 0)
    return base + bonus


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    service_tier: str = "standard",
) -> float:
    mid = (model or "").strip().lower()
    rates = MODEL_PRICING_PER_1M.get(mid)
    if rates is None:
        return 0.0
    in_rate, out_rate = rates
    mult = FLEX_DISCOUNT_MULTIPLIER if (service_tier or "").lower() == "flex" else 1.0
    cost = ((max(0, input_tokens) * in_rate) + (max(0, output_tokens) * out_rate)) / 1_000_000.0
    return round(cost * mult, 6)


def usage_ledger_path() -> Path:
    return Path(config.STATE_DIR) / "llm" / "usage_ledger.jsonl"


def record_usage(record: LLMUsageRecord) -> None:
    default_state = str(Path(os.path.expanduser(config.settings.LIBRARY_BASE_DIR)) / "state")
    if os.getenv("PYTEST_CURRENT_TEST") and os.path.abspath(config.STATE_DIR) == os.path.abspath(default_state):
        return
    path = usage_ledger_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = record.model_dump_json() + "\n"
        with _usage_write_lock:
            with path.open("a", encoding="utf-8") as f:
                f.write(line)
    except OSError as e:
        logger.debug(f"Could not append LLM usage record: {e}")


def load_usage_records(month: str | None = None) -> list[LLMUsageRecord]:
    path = usage_ledger_path()
    if not path.exists():
        return []
    records: list[LLMUsageRecord] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = LLMUsageRecord.model_validate_json(line)
                if month and not rec.timestamp.startswith(month):
                    continue
                records.append(rec)
            except Exception:
                continue
    except OSError:
        return []
    return records


def summarize_monthly_usage(month: str | None = None) -> dict[str, Any]:
    target_month = month or datetime.now(timezone.utc).strftime("%Y-%m")
    records = load_usage_records(month=target_month)
    total_cost = 0.0
    upgrade_cost = 0.0
    total_in = 0
    total_out = 0
    by_model: dict[str, dict[str, Any]] = {}
    by_tier: dict[str, float] = {}

    for rec in records:
        total_cost += rec.estimated_cost_usd
        if rec.usage_tag == "summary_upgrade":
            upgrade_cost += rec.estimated_cost_usd
        total_in += rec.input_tokens
        total_out += rec.output_tokens
        m_bucket = by_model.setdefault(
            rec.model, {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
        )
        m_bucket["calls"] += 1
        m_bucket["input_tokens"] += rec.input_tokens
        m_bucket["output_tokens"] += rec.output_tokens
        m_bucket["cost_usd"] = round(m_bucket["cost_usd"] + rec.estimated_cost_usd, 6)
        by_tier[rec.service_tier] = round(by_tier.get(rec.service_tier, 0.0) + rec.estimated_cost_usd, 6)

    budget = float(config.LLM_UPGRADE_MONTHLY_BUDGET_USD)
    return {
        "month": target_month,
        "total_calls": len(records),
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_cost_usd": round(total_cost, 4),
        "upgrade_cost_usd": round(upgrade_cost, 4),
        "monthly_upgrade_budget_usd": round(budget, 4),
        "upgrade_budget_remaining_usd": round(max(0.0, budget - upgrade_cost), 4),
        "by_model": by_model,
        "by_service_tier": by_tier,
    }
