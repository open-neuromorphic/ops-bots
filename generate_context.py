#!/usr/bin/env python3
import argparse
import fnmatch
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.manifest import BOTS, CORE_FILES

TMP_DIR = PROJECT_ROOT / "tmp"
DEFAULT_OUTPUT_FILENAME = "ops-bots-code-dump.md"

EXCLUDED_DIRS = {
    ".git", ".idea", ".vscode", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".venv", "venv", "tmp", "logs", "secrets", "dist", "build"
}

EXCLUDED_FILES_PATTERNS = [
    ".DS_Store", "*.pyc", "*~", "*.pid", ".*.pid", "*.log",
    "discord-bot-code-dump.md", "ops-bots-code-dump.md", "context-*.md",
    "onm_website_hugo_code_bundle.md", "credentials.json", "token*.json"
]

INCLUDE_PATTERNS = [
    "*.py", "*.pyi", "requirements.txt", "pyproject.toml", "pytest.ini",
    "AI.md", "README.md", "*.j2", "*.json", "*.yaml", "*.yml",
    "*.sh", "*.service", "*.env.example"
]

PEM_PRIVATE_KEY_RE = re.compile(r"-----BEGIN\s+(?:[A-Z0-9]+\s+)*PRIVATE KEY-----")
JSON_SECRET_VALUE_RE = re.compile(r'"(?:client_secret|refresh_token|private_key)"\s*:\s*"[^\s"]{16,}"', re.IGNORECASE)
PY_SECRET_ASSIGN_RE = re.compile(r'(?i)\b(?:client_secret|refresh_token|private_key)\s*=\s*["\'][A-Za-z0-9/+=._-]{16,}["\']')


def log(message: str) -> None:
    print(f"[CONTEXT GEN] {message}", file=sys.stderr)


def should_ignore(path: Path, root: Path, output_file: Path | None = None) -> bool:
    if output_file and path.resolve() == output_file.resolve():
        return True
    rel_parts = path.relative_to(root).parts
    if any(part in EXCLUDED_DIRS or part.endswith(".egg-info") for part in rel_parts):
        return True
    if path.name == ".env" or (path.name.startswith(".env.") and path.name != ".env.example"):
        return True
    if any(fnmatch.fnmatch(path.name, pattern) for pattern in EXCLUDED_FILES_PATTERNS):
        return True
    return False


def should_include(filename: str) -> bool:
    return any(fnmatch.fnmatch(filename.lower(), pattern.lower()) for pattern in INCLUDE_PATTERNS)


def walk_repo_files(root: Path, output_file: Path | None = None) -> list[Path]:
    repo_files: list[Path] = []
    for current_dir_str, dir_names, file_names in os.walk(root, topdown=True):
        current_path = Path(current_dir_str)
        dir_names[:] = sorted(
            d for d in dir_names
            if d not in EXCLUDED_DIRS
            and not d.endswith(".egg-info")
            and (not d.startswith(".") or d == ".github")
        )
        for filename in sorted(file_names):
            file_path = current_path / filename
            if not should_ignore(file_path, root, output_file):
                repo_files.append(file_path)
    repo_files.sort()
    return repo_files


def get_bot_allowed_paths(bot_name: str) -> list[str]:
    manifest = BOTS[bot_name]
    paths = [
        "README.md",
        "AI.md",
        ".env.example",
        "bot_config.example.json",
        "generate_context.py",
        "templates/",
        manifest.entrypoint,
    ]
    for cog in manifest.cogs:
        paths.append(cog.replace(".", "/") + ".py")
    paths.extend(manifest.dependencies)
    paths.extend(CORE_FILES)
    return paths


def is_path_in_bot_scope(file_path: Path, allowed_paths: list[str]) -> bool:
    rel_path = file_path.relative_to(PROJECT_ROOT).as_posix()
    for allowed in allowed_paths:
        if allowed.endswith("/") and rel_path.startswith(allowed):
            return True
        if rel_path == allowed:
            return True
    return False


def get_changed_files_since(git_ref: str) -> set[str]:
    try:
        if git_ref.lower() == "yesterday":
            cmd = ["git", "log", "--since=24 hours ago", "--name-only", "--pretty=format:"]
        else:
            cmd = ["git", "diff", "--name-only", git_ref, "HEAD"]
        res = subprocess.run(cmd, capture_output=True, text=True, cwd=PROJECT_ROOT, check=True)
        changed = {line.strip() for line in res.stdout.splitlines() if line.strip()}

        status_res = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            capture_output=True, text=True, cwd=PROJECT_ROOT, check=True
        )
        for line in status_res.stdout.splitlines():
            if len(line) > 3:
                path_part = line[3:].strip()
                if " -> " in path_part:
                    path_part = path_part.split(" -> ")[-1]
                changed.add(path_part)
        return changed
    except subprocess.CalledProcessError as e:
        err = e.stderr.strip() if e.stderr else str(e)
        log(f"Error: Failed to resolve '--since {git_ref}': {err}")
        sys.exit(1)


def find_relevant_files(
    all_repo_files: list[Path],
    scope_dir: str | None = None,
    bot_name: str | None = None,
    changed_files: set[str] | None = None,
    exclude_tests: bool = False,
) -> list[Path]:
    if scope_dir:
        scan_root = PROJECT_ROOT / scope_dir
        if not scan_root.exists():
            log(f"Error: Target directory {scan_root} does not exist.")
            sys.exit(1)
        normalized_prefix = Path(scope_dir).as_posix().strip("/")
        scope_prefix = None if normalized_prefix in ("", ".") else normalized_prefix
    else:
        scope_prefix = None

    allowed_paths = get_bot_allowed_paths(bot_name) if bot_name else None
    if allowed_paths:
        log(f"Scoping context strictly to bot profile: '{bot_name}'")

    relevant_files: list[Path] = []
    for file_path in all_repo_files:
        rel_path = file_path.relative_to(PROJECT_ROOT).as_posix()
        if scope_prefix and rel_path != scope_prefix and not rel_path.startswith(scope_prefix + "/"):
            continue
        if exclude_tests and (rel_path == "tests" or rel_path.startswith("tests/")):
            continue
        if not should_include(file_path.name):
            continue
        if allowed_paths and not is_path_in_bot_scope(file_path, allowed_paths):
            continue
        if changed_files is not None and rel_path not in changed_files:
            continue
        relevant_files.append(file_path)

    gen_path = PROJECT_ROOT / "generate_context.py"
    if changed_files is None and not scope_prefix and gen_path.exists() and gen_path not in relevant_files:
        relevant_files.append(gen_path)

    relevant_files.sort()

    readme_path = PROJECT_ROOT / "README.md"
    if readme_path in relevant_files:
        relevant_files.remove(readme_path)
        relevant_files.insert(0, readme_path)
    elif readme_path.exists() and not scope_prefix and changed_files is None:
        relevant_files.insert(0, readme_path)

    log(f"Found {len(relevant_files)} relevant project files.")
    return relevant_files


def get_markdown_lang(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    mapping = {
        ".py": "python",
        ".pyi": "python",
        ".md": "markdown",
        ".txt": "text",
        ".json": "json",
        ".j2": "jinja",
        ".yaml": "yaml",
        ".yml": "yaml",
        ".toml": "toml",
        ".sh": "bash",
        ".service": "ini",
        ".ini": "ini",
    }
    if ext == ".env" or filename.startswith(".env"):
        return "env"
    return mapping.get(ext, "")


def get_fence(content: str) -> str:
    max_run = 0
    for match in re.finditer(r"`+", content):
        if len(match.group(0)) > max_run:
            max_run = len(match.group(0))
    return "`" * max(3, max_run + 1)


def should_skip_content(filename: str, content: str) -> bool:
    if filename in {"generate_context.py", "formatter.py"}:
        return False
    return bool(
        PEM_PRIVATE_KEY_RE.search(content)
        or JSON_SECRET_VALUE_RE.search(content)
        or PY_SECRET_ASSIGN_RE.search(content)
    )


def build_ai_directive(
    bot_name: str | None = None,
    scope_dir: str | None = None,
    since: str | None = None,
    exclude_tests: bool = False,
    mode: str = "code",
) -> str:
    scope_parts = []
    if bot_name:
        scope_parts.append(f"bot=`{bot_name}`")
    if scope_dir:
        scope_parts.append(f"dir=`{scope_dir}`")
    if since:
        scope_parts.append(f"since=`{since}`")
    if exclude_tests:
        scope_parts.append("no-tests")
    if mode != "code":
        scope_parts.append(f"mode=`{mode}`")
    scope_desc = ", ".join(scope_parts) if scope_parts else "full repository"

    if mode == "spec":
        rules_block = """RULES (AGENT HANDOFF / ARCHITECTURAL SPEC MODE):
1. **Purpose:** This bundle is being used for deep deterministic architecture, refactoring design, or exhaustive auditing before handing off execution to a coding agent (Antigravity) that has direct filesystem, git, and `pytest` access.
2. **Output format (No giant heredocs):** Do NOT emit full-file rewrites, bash heredoc scripts, or commit messages unless explicitly asked. Instead produce:
   - **Architecture & Root-Cause Analysis:** Exact invariants, callers, async/state hazards, and coupling points observed across the codebase.
   - **File-by-File Change Contract:** Exact target paths, function/class signatures, Pydantic model or manifest changes, and behavioral rules to implement.
   - **Edge Cases & Regression Risks:** Specific callers, Discord UI limits (`custom_id` <= 100 chars), tier boundaries, and failure modes to preserve.
   - **Verification Plan:** Concrete `pytest` cases to add/run, `py_compile` / `ops/` checks, and runtime restart/sync requirements.
3. **Ops Bots invariants to uphold:**
   - **Layer separation:** `cogs/` -> `pipeline/` -> `services/` -> `models/`; Jinja2 prompts/reports in `templates/` via `utils/template.py`.
   - **Async discipline:** Never block the `discord.py` event loop with sync I/O; wrap blocking work in `asyncio.to_thread(...)` or use `*_async` stores and `services/http.get_session()`.
   - **Config, auth & state:** Settings from `config.py`; permissions via `utils/checks.require_clearance(...)`; persistent state in `STATE_DIR`, volatile data in `CACHE_DIR`; HITL summarization proposes to `meta/pending_review.json`.
   - **Manifest closure:** Any new/renamed cog, entrypoint, or dependency must be reflected in `core/manifest.py` (`BOTS`/`CORE_FILES`)."""
    else:
        rules_block = """RULES:
1. **Token efficiency:** No decorative comment blocks (e.g., `# ---` or `// ---`). Keep comments dense and purposeful.
2. **Complete files only:** Always output complete file contents — never truncated snippets, ellipses placeholders, or raw diffs.
3. **Delivery format & response-size budget:**
   - **Single-file edit:** One complete fenced code block with the relative filename immediately above (`**path/to/file.py**`).
   - **Multi-file edits:** Provide a self-contained bash script using flat single-quoted heredocs (`cat <<'__OPS_FILE_EOF__' > path/to/file.py`) writing complete files (`mkdir -p` / `mv` / `cp` / `rm` as needed) so changes apply cleanly from CLI and can be inspected via `git diff`. Never nest heredocs inside heredocs. Wrap multi-file scripts inside a subshell (`(\\nset -euo pipefail\\n...\\n)`) and **never** emit bare top-level `set -e` / `set -euo pipefail` (pasting bare `set -e` into an interactive shell closes the user's terminal/PyCharm console on any subsequent non-zero exit such as a failing `pytest` run).
   - **Large refactors (multi-turn splitting):** To avoid output timeouts or truncation, keep any single response under **~1,200 lines of code (<= 8–10 files)**. If a change spans more files, partition it into numbered, `pytest`-passing batches (e.g., *Part 1 of N*), deliver only Part 1, summarize what remaining parts will cover, and wait for the user to prompt `"continue"` before emitting the next batch.
   - **Bulk data/config/state migrations:** Provide a Python 3 stdlib-compatible script (dry-run by default, `--apply` to write) so large refactors or `LIBRARY_BASE_DIR` data migrations run deterministically without manual edits.
4. **Ops Bots conventions:**
   - **Layer separation:** `cogs/` (Discord UI/slash commands) -> `pipeline/` (processing/logic) -> `services/` (external APIs & storage) -> `models/` (Pydantic schemas); Jinja2 prompts/reports live in `templates/` via `utils/template.py`.
   - **Async discipline:** Never block the `discord.py` event loop with sync I/O (`requests`, `subprocess`, heavy file I/O, Google API client); wrap blocking work in `asyncio.to_thread(...)` or use `TypedStateStore.*_async` / `SQLiteStateStore.*_async` and `services/http.get_session()`.
   - **Config, auth & Discord utils:** Read settings/paths from `config.py` (`bot_config.json` + `secrets/.env`); enforce permissions with `utils/checks.require_clearance(...)`; resolve channels via `utils/discord_utils.resolve_text_channel(...)`.
   - **State vs. Cache & HITL:** Persistent state (`ONRState`, `MenuSession`) belongs in `services/state_store.py` (`STATE_DIR`); disposable payloads belong in `services/cache.py` (`CACHE_DIR`). AI summarization must propose updates to `meta/pending_review.json` and never silently mutate `threads_ledger.json`.
   - **Manifest & UI limits:** Update `core/manifest.py` (`BOTS`/`CORE_FILES`) when adding/renaming cogs, entrypoints, or dependencies. Interactive menus (`utils/menu_framework.py`) must keep `MenuButton` `custom_id` <= 100 chars.
5. **Verification & Commit:** Include concrete testing/verification steps (e.g., `pytest`, `python -m py_compile`, relevant `ops/` checks, `onm-bot.service` restart or `/onm-sync` if slash command signatures changed) plus any follow-up/TODOs, and end every response with a commit message stating **WHY** and **GOAL**."""

    return f"""# SYSTEM PROMPT & CONTEXT - ONM OPS BOTS

SCOPE: {scope_desc} (generated `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}` from `{PROJECT_ROOT.name}`).
TARGET: This bundle contains the **ONM Ops Bots** infrastructure codebase (`generate_context.py`), NOT an organizational history Context Engine bundle (which Scribe compiles at runtime via `context_engine/`, `/onm-context`, or `/onm-scribe`) and NOT the external Hugo website repository (`open-neuromorphic.github.io` is only a remote PR target for `onm-content-ops`).

STACK & ARCHITECTURE:
- Runtime: Python 3 + `discord.py` 2.4.0 (`GroupCog`, `DynamicItem` interactive menus) + Pydantic v2 (`pydantic-settings`) + `aiohttp` + Jinja2 + `BeautifulSoup4`/`lxml` + `Pillow` + Google Workspace APIs + `pytest`.
- Multi-bot suite (`core/manifest.py`, `core/bot_factory.py`):
  - `onm-scribe` (`run_onm_scribe.py`): server analytics/reporting (`pipeline/reporting/`) + AI Context Engine (`context_engine/`, `pipeline/summarize/`) + read-only ops inspection (`ops/discord_inspect.py`, `ops/sync_cross_plane.py`).
  - `onm-content-ops` (`run_onm_content_ops.py`): GitHub issues & Hugo website PR automation (`pipeline/pr_automation/`) + calendar/Discord event sync (`cogs/event_ops.py`).
  - `onm-research` (`run_onm_research.py`): ONR arXiv scraper, voting/thread state machine, weekly digest & handoffs (`pipeline/onr/`, `services/arxiv.py`).
- LLM routing (`services/llm.py`): `TaskType.STRONG` and multimodal/vision requests route directly to Gemini (with model fallback chain) when `GEMINI_API_KEY` is set; `TaskType.FAST` tries local `llama.cpp` (`http://127.0.0.1:8080`) first with silent fallback to Gemini.
- External data dir (`config.LIBRARY_BASE_DIR`, default `~/Documents/onm-library`): `sources/`, `artifacts/`, `meta/` (`entity_glossary.json`, `threads_ledger.json`, `pending_review.json`, `cross_plane_state.json`, `partner_pipeline.json`), `cache/` (volatile), `state/` (persistent).

{rules_block}
"""


def build_directory_map(all_repo_files: list[Path]) -> str:
    rel_paths = [p.relative_to(PROJECT_ROOT).as_posix() for p in all_repo_files]
    return (
        "## DIRECTORY MAP\n"
        "> *Non-ignored files in the repository.*\n\n"
        "```text\n"
        + "\n".join(rel_paths)
        + "\n```\n"
    )


def build_git_history_section() -> str:
    lines = [
        "## RECENT ACTIVITY LOG (Git History)",
        "> *Last 10 commits in this repository for change context and regression awareness.*",
        ""
    ]
    try:
        fmt = "--pretty=format:---COMMIT---%n%cd | [%h] %s"
        result = subprocess.run(
            ["git", "log", "-n", "10", "--name-status", fmt, "--date=format:%Y-%m-%d %H:%M"],
            capture_output=True, text=True, cwd=PROJECT_ROOT, check=True
        )
        if not result.stdout.strip():
            lines.append("*No git history found.*")
        else:
            for commit in result.stdout.strip().split("---COMMIT---"):
                commit = commit.strip()
                if not commit:
                    continue
                parts = commit.splitlines()
                lines.append(f"**{parts[0]}**")
                files_modified = [
                    f"  - `{line.strip()}`"
                    for line in parts[1:]
                    if re.match(r"^[A-Z]\d*\s+(.+)", line.strip())
                ]
                if files_modified:
                    lines.extend(files_modified)
                lines.append("")
    except Exception as e:
        lines.append(f"*(Could not read git history: {e})*")
    return "\n".join(lines)


def create_context_file(
    scope_dir: str | None = None,
    bot_name: str | None = None,
    since: str | None = None,
    with_git_history: bool = False,
    out_path: str | None = None,
    exclude_tests: bool = False,
    mode: str = "code",
) -> None:
    log(f"Project Root: {PROJECT_ROOT}")

    if out_path:
        target_output_file = Path(out_path).resolve()
    elif bot_name:
        suffix = "-spec" if mode == "spec" else ""
        target_output_file = TMP_DIR / f"context-{bot_name}{suffix}.md"
    elif scope_dir:
        slug = scope_dir.strip("/").replace("/", "_") or "root"
        suffix = "-spec" if mode == "spec" else ""
        target_output_file = TMP_DIR / f"context-{slug}{suffix}.md"
    else:
        target_output_file = TMP_DIR / ("ops-bots-spec-dump.md" if mode == "spec" else DEFAULT_OUTPUT_FILENAME)

    try:
        target_output_file.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log(f"Error: Could not create output directory {target_output_file.parent}: {e}")
        sys.exit(1)

    all_repo_files = walk_repo_files(PROJECT_ROOT, target_output_file)
    changed_files = get_changed_files_since(since) if since else None
    files_to_process = find_relevant_files(
        all_repo_files, scope_dir, bot_name, changed_files, exclude_tests=exclude_tests
    )

    sections = [
        build_ai_directive(
            bot_name=bot_name, scope_dir=scope_dir, since=since, exclude_tests=exclude_tests, mode=mode
        ),
        build_directory_map(all_repo_files),
    ]
    if with_git_history:
        sections.append(build_git_history_section())

    sections.append("## CODEBASE SOURCE FILES\n")

    if not files_to_process:
        sections.append("> *No files matched the current scope and filter parameters.*\n")
    else:
        for file_path in files_to_process:
            relative_path = file_path.relative_to(PROJECT_ROOT).as_posix()
            log(f"  Adding content of: {relative_path}")
            lang = get_markdown_lang(file_path.name)
            sections.append(f"**{relative_path}**")

            try:
                content = file_path.read_text(encoding="utf-8", errors="ignore")
                if should_skip_content(file_path.name, content):
                    log(f"Warning: Skipped {relative_path} due to suspicious secret patterns.")
                    sections.append(f"> **SKIPPED `{relative_path}`: Suspicious secret patterns detected.**\n")
                    continue

                if ".env" in file_path.name:
                    sections.append("> **WARNING: Config file (POTENTIAL SECRETS - HANDLE WITH CARE)**")

                fence = get_fence(content)
                body = content if content.endswith("\n") or not content else content + "\n"
                sections.append(f"{fence}{lang}\n{body}{fence}\n")
            except Exception as e:
                log(f"Warning: Failed to read content from {relative_path}: {e}")
                sections.append(f"> **FAILED TO READ/DECODE `{relative_path}`**\n")

    sections.append("--- END OF PROJECT CONTEXT ---\n")
    final_output = "\n".join(sections)

    try:
        target_output_file.write_text(final_output, encoding="utf-8")
    except IOError as e:
        log(f"Error: Could not write to output file {target_output_file}: {e}")
        sys.exit(1)

    size_bytes = target_output_file.stat().st_size
    size_kb = size_bytes / 1024
    est_tokens = len(final_output) // 4
    try:
        display_path = target_output_file.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        display_path = str(target_output_file)
    log(
        f"Generated {display_path} "
        f"({len(files_to_process)} files, {size_kb:.1f} KB, ~{est_tokens:,} est. tokens)"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate an economical AI context bundle for developing the ONM Ops Bots infrastructure."
    )
    parser.add_argument("--dir", type=str, default=None, help="Scope context generation to a specific subdirectory.")
    parser.add_argument(
        "--bot",
        type=str,
        default=None,
        choices=sorted(BOTS.keys()),
        help="Scope context to a specific bot defined in core/manifest.py.",
    )
    parser.add_argument("--since", type=str, default=None, help="Only bundle files changed since a git ref or 'yesterday'.")
    parser.add_argument("--with-git-history", action="store_true", help="Include the last 10 git commits in the bundle.")
    parser.add_argument("--no-tests", action="store_true", help="Exclude the tests/ directory from bundled source files.")
    parser.add_argument(
        "--mode",
        choices=["code", "spec"],
        default="code",
        help="Prompt directive mode: 'code' (complete files/heredoc apply scripts) or 'spec' (architectural spec & contracts for coding-agent handoff).",
    )
    parser.add_argument("--out", type=str, default=None, help="Optional custom output file path.")
    args = parser.parse_args()

    create_context_file(
        scope_dir=args.dir,
        bot_name=args.bot,
        since=args.since,
        with_git_history=args.with_git_history,
        out_path=args.out,
        exclude_tests=args.no_tests,
        mode=args.mode,
    )


if __name__ == "__main__":
    main()
