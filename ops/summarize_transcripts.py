#!/usr/bin/env python3
import argparse
import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import config
from context_engine.library_index import ContextLibrary
from pipeline.summarize.transcript import summarize_stale_transcripts
from services.http import close_session
from services.llm import GeminiAPIError


async def _run(args) -> None:
    try:
        lib = ContextLibrary()
        count = await summarize_stale_transcripts(
            lib,
            force=args.force,
            max_items=args.limit,
            delay_seconds=args.delay,
        )
        print(f"✅ Summarization complete. Generated new summaries for {count} transcripts.")
    except GeminiAPIError as e:
        print(f"⚠️ Stopped after Gemini API error (progress saved to library.json): {e}")
        sys.exit(1)
    finally:
        await close_session()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    parser = argparse.ArgumentParser(description="Summarize stale or new transcripts using AI.")
    parser.add_argument("--force", action="store_true", help="Force summarization of all transcripts, ignoring cache.")
    parser.add_argument("--limit", type=int, default=None, help="Max LLM calls in this run (useful for Free Tier 20 RPD).")
    parser.add_argument("--delay", type=float, default=0.0, help="Seconds to pause between LLM calls (e.g. 12 for 5 RPM Free Tier).")
    args = parser.parse_args()

    print(
        f"🤖 Starting transcript summarization pipeline "
        f"(Primary: {config.LLM_STRONG_MODEL} [{config.LLM_STRONG_THINKING_LEVEL}], "
        f"Fallback: {config.LLM_STRONG_FALLBACK_MODEL}, Force: {args.force})..."
    )
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
