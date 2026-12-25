#!/usr/bin/env python3
import argparse
import asyncio
import os
import socket
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import config
from models.requests import LLMRequest
from services.http import close_session
from services.llm import (
    _DEPRECATED_MODELS,
    _call_gemini,
    clear_model_cooldowns,
    get_gemini_model_chain,
    resolve_thinking_level,
    route_with_retry,
)


def _check_tcp_connectivity(host: str = "generativelanguage.googleapis.com", port: int = 443) -> None:
    print("\n=== NETWORK PREFLIGHT (3s TCP timeout) ===", flush=True)
    for label, family in (("IPv4", socket.AF_INET), ("IPv6", socket.AF_INET6)):
        t0 = time.monotonic()
        try:
            infos = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
            addr = infos[0][4]
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.settimeout(3.0)
                sock.connect(addr)
            ms = (time.monotonic() - t0) * 1000
            print(f"  ✅ {label} TCP connect to {addr[0]}:{port} ok ({ms:.0f} ms)", flush=True)
        except Exception as e:
            ms = (time.monotonic() - t0) * 1000
            print(f"  ⚠️  {label} failed ({ms:.0f} ms): {e}", flush=True)


async def _probe_model(model: str, thinking: str, timeout_s: float, service_tier: str = "standard") -> bool:
    req = LLMRequest(
        task_type="strong",
        prompt="Reply with the single word OK.",
        model_override=model,
        thinking_level=thinking,
        service_tier=service_tier,
        usage_tag="cli_probe",
        timeout_seconds=timeout_s,
    )
    resolved = resolve_thinking_level(model, thinking, "strong")
    print(f"  -> Probing {model:22s} (thinking={resolved:6s}, tier={service_tier:8s}, timeout={timeout_s:.0f}s)...", end=" ", flush=True)
    t0 = time.monotonic()
    try:
        resp = await _call_gemini(req, model_override=model)
        dt = time.monotonic() - t0
        print(
            f"✅ {dt:5.2f}s | tier={resp.service_tier} | in={resp.input_tokens} out={resp.output_tokens} "
            f"(${resp.estimated_cost_usd:.5f}) | reply={resp.content.strip()[:40]!r}",
            flush=True,
        )
        return True
    except asyncio.TimeoutError:
        dt = time.monotonic() - t0
        print(f"❌ TIMEOUT after {dt:.1f}s", flush=True)
        return False
    except Exception as e:
        dt = time.monotonic() - t0
        print(f"❌ {dt:5.2f}s | {type(e).__name__}: {e}", flush=True)
        return False


async def _run(args) -> None:
    try:
        print("=== EFFECTIVE GEMINI CONFIG ===", flush=True)
        print(f"GEMINI_API_KEY set:        {'YES' if config.GEMINI_API_KEY else 'NO'}", flush=True)
        print(f"Strong fallback chain:     {get_gemini_model_chain('strong')}", flush=True)
        print(f"Fast fallback chain:       {get_gemini_model_chain('fast')}", flush=True)

        for label, val in (
            ("LLM_STRONG_MODEL", config.LLM_STRONG_MODEL),
            ("LLM_STRONG_FALLBACK_MODEL", config.LLM_STRONG_FALLBACK_MODEL),
            ("LLM_FAST_MODEL", config.LLM_FAST_MODEL),
        ):
            if val in _DEPRECATED_MODELS:
                print(f"⚠️  WARNING: {label}='{val}' is deprecated (likely overridden in secrets/.env)!", flush=True)

        if not config.GEMINI_API_KEY:
            print("❌ GEMINI_API_KEY is missing in secrets/.env.", flush=True)
            sys.exit(1)

        _check_tcp_connectivity()

        print("\n=== DIRECT GEMINI MODEL PROBES ===", flush=True)
        clear_model_cooldowns()
        results = []
        if args.upgrades:
            results.append(await _probe_model("gemini-4-hydrogen", "low", args.timeout, "standard"))
            results.append(await _probe_model("gemini-4-hydrogen", "low", args.timeout, "flex"))
            results.append(await _probe_model("gemini-4-neon", "low", args.timeout, "standard"))
            results.append(await _probe_model("gemini-4-neon", "low", args.timeout, "flex"))
        else:
            results.append(await _probe_model("gemini-4-hydrogen", "low", args.timeout))
            results.append(await _probe_model("gemini-4-hydrogen", "high", args.timeout))
            results.append(await _probe_model("gemini-4-hydrogen", "xhigh", args.timeout))
            results.append(await _probe_model("gemini-4-neon", "low", args.timeout, "standard"))
            results.append(await _probe_model("gemini-4-neon", "low", args.timeout, "flex"))
            results.append(await _probe_model("gemini-3.8-flash", "high", args.fallback_timeout))
            results.append(await _probe_model("gemini-3.6-flash", "high", args.timeout))
            if args.all:
                results.append(await _probe_model("gemini-3.5-flash-lite", "high", args.timeout))
                results.append(await _probe_model("gemini-3.5-flash-lite", "minimal", args.timeout))

        if args.route:
            print("\n=== END-TO-END route_with_retry TEST ===", flush=True)
            clear_model_cooldowns()
            req = LLMRequest(task_type="strong", prompt="Reply with the single word OK.", timeout_seconds=args.timeout)
            resp = await route_with_retry(req, max_attempts=2)
            print(f"  ✅ Routed via: {resp.model_used} -> {resp.content.strip()[:40]!r}", flush=True)

        if not any(results):
            sys.exit(1)
    finally:
        await close_session()


def main():
    parser = argparse.ArgumentParser(description="Smoke-test GEMINI_API_KEY against primary, Neon, Flex, and fallback models.")
    parser.add_argument("--upgrades", action="store_true", help="Quickly test Hydrogen/Neon on Standard & Flex tiers.")
    parser.add_argument("--all", action="store_true", help="Also probe LLM_FAST_MODEL levels.")
    parser.add_argument("--route", action="store_true", help="Test route_with_retry end-to-end (including automatic fallback).")
    parser.add_argument("--timeout", type=float, default=30.0, help="Per-probe HTTP timeout in seconds (default: 30).")
    parser.add_argument("--fallback-timeout", type=float, default=75.0, help="Timeout for gemini-3.8-flash probe (default: 75).")
    args = parser.parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
