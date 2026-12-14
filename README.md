# Open Neuromorphic (ONM) Discord Bot Suite & Context Engine

> **Note to AI Assistants:** This document maps repository boundaries, data structures, and permission models for the ONM Ops Bots codebase.

The Open Neuromorphic bot suite is a distributed system of specialized bots built on a shared context and pipeline framework:

1. **Scribe (`onm-scribe`):** Server analytics, the AI Context Engine (`context_engine/`, `library.json`), Fireflies transcript archiving/pruning, daily Discord history sync, and summarization governed by a human-in-the-loop review queue (`meta/pending_review.json`).
2. **Content Ops (`onm-content-ops`):** GitHub issue management, synchronized Google Calendar + Discord events, and automated Hugo website PR drafting/staging.
3. **Research (`onm-research`):** The ONR (Open Neuromorphic Research) arXiv listener, SQLite-indexed voting/thread state machine (`state/researchbot/onr.db`), weekly debug JSON exports, and registry handoffs.

AI-generated conclusions never silently become institutional memory: proposed thread updates queue in `meta/pending_review.json` until explicitly accepted or rejected by an admin.

---

## Codebase Architecture & Module Map

- `cogs/` - **Discord UI Layer:** Slash commands, interactive `MenuButton` views (`utils/menu_framework.py`), and modals. Delegates business logic to `pipeline/` and `services/`.
- `context_engine/` - **Data & Storage Layer:** Manages `library.json`, filters by `audience_tier` (`public` < `volunteer` < `onr_dev` < `ec`), redacts secrets, and compiles XML bundles.
- `core/` - **Application Lifecycle:** Centralized `ONMBot` runner (`bot_factory.py`) and `manifest.py` (multi-bot routing and context scoping).
- `models/` - **Pydantic Schemas:** Strong typing for `LibraryEntry`, GitHub API, LLM requests, ONR state, Fireflies sync, and meta ledgers.
- `pipeline/` - **Heavy Processing:** Ingestion (`fireflies`, `discord_history`, `github_repo`, `github_activity`, stubbed `fathom`), summarization (`transcript`, `monthly_digest`, `guide`), PR automation (`pr_automation/`), reporting (`reporting/`), and ONR (`onr/`).
- `services/` - **External APIs & Storage:** LLM router (`llm.py`), disk cache (`cache.py`), SQLite & JSON state stores (`state_store.py`), GitHub API/git (`github.py`), arXiv (`arxiv.py`), entity resolution (`entity_lookup.py`), and Google Calendar (`google_calendar.py`).
- `ops/` - **CLI & Maintenance Tooling:** `sync_sources.py`, `sync_snapshot_docs.py`, `fireflies_sync.py`, `cleanup_library.py`, `migrate_onr_sqlite.py`, `summarize_transcripts.py`, `run_monthly_digest.py`, `build_guide.py`, `review_queue.py`, `test_gemini.py`, `restart.py`, `tray_app.py`.
- `utils/` - **Shared Helpers:** RBAC checks (`checks.py`), Discord helpers (`discord_utils.py`), templates (`template.py`), interactive menus (`menu_framework.py`), and time parsing (`time_utils.py`).

---

## 1. Command Reference

Access is governed by `config.OPERATION_ROLES` (`ec_admin`, `onr_dev`, `volunteer_technical`, `volunteer_content`).

### Interactive Dashboards

| Command | Bot | Purpose | Clearance |
|---|---|---|---|
| `/onm-scribe` | Scribe | Context Engine dashboard: bundles, summarizer, Fireflies sync/prune/reclassify, guide & EC digest triggers, Review Queue, full sync. | `ec_admin` |
| `/onm-content-ops` | Content Ops | Browse open GitHub issues, stage Hugo PR drafts, publish PRs to production. | `volunteer_technical` |
| `/onm-research` | Research | Browse recent open-source arXiv discoveries and track community discussion states. | `volunteer_technical` |

### Key Slash Commands

- **Context Engine (`/onm-context`):** `build` (supports `since` like `30d` or `YYYY-MM-DD`, `tier` capped to `onr_dev` or `ec`), `digest`, `thread-status`, `who-is` (`ec_admin` / `onr_dev`).
- **PR & Events (`/onm-pr`, `/onm-project`, `/onm-event-setup`):** `preview`, `set-images`, `approve`, `status`, `my-issues`, `list-issues`, `create-issue`, `export-issues`, synchronized Google Calendar + Discord events (`volunteer_technical`).
- **ONR Research (`/onr`, `/onm-ident-*`):** `recent`, `submit`, `get`, `debug`, `weekly-json` (`ec_admin`/`volunteer_technical` for non-self recipients), `sync`, `report`, `state-list`, `state-rm`, `onm-ident-link`, `onm-ident-verify`.
- **Server Reporting:** `/onm-top-contributors-report`, `/onm-role-analysis-report`, `/onm-channel-topics-report`, `/onm-inactive-channels-report`, `/onm-generate-activity-digest`, `/onm-leadership-digest`, `/onm-get-user-data`, `/onm-user-acquisition-report` (`ec_admin`).

---

## 2. Context Engine, Library Sync, & Tier Isolation

1. **Sources & Sync:** `ScribeMenuCog` polls Fireflies every 12h and runs a daily 24h sync across recent/unfinalized Discord channel months, GitHub snapshots (`ops/sync_snapshot_docs.py`), and local transcripts (`ops/sync_sources.py`).
2. **Staleness Tracking:** `LibraryEntry` tracks `content_hash` (ingestion) separately from `summary_source_hash` (summarization) so `summarize_stale_transcripts()` catches modified logs accurately.
3. **Audience Tiers:** Every source carries an `audience_tier` (`public`, `volunteer`, `onr_dev`, `ec`). Non-EC bundles strip private glossary `notes` and `guide_context.md`, using sanitized alias maps instead.
4. **LLM Routing (`services/llm.py`):** `TaskType.STRONG` and multimodal requests route directly to Gemini (`gemini-4-hydrogen` primary with automatic fallback across `3.8-flash` / `3.6-flash` / `3.5-flash-lite`) when `GEMINI_API_KEY` is configured. `TaskType.FAST` tries local `llama.cpp` (`http://127.0.0.1:8080`) first and falls back silently to Gemini.

---

## 3. Environment & Maintenance

Configuration lives in `secrets/.env` (tokens/API keys) and `bot_config.json` (channel IDs, watched repos, Fireflies rules, ONR query/schedule).

- **Start / Restart:** `python ops/restart.py` (uses `systemctl --user restart onm-bot.service` or local tray PIDs).
- **Library Maintenance:** `python ops/cleanup_library.py [--apply]`, `python ops/fireflies_sync.py`, `python ops/migrate_onr_sqlite.py [--apply]`, `python ops/test_gemini.py --route`.
- **Fathom Note:** `FathomApiClient` remains stubbed (`NotImplementedError`); legacy Fathom transcripts remain indexed read-only while active meeting ingestion uses Fireflies.
