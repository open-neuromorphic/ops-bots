#!/usr/bin/env python3
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.manifest import BOTS, CORE_FILES

TMP_DIR = PROJECT_ROOT / "tmp"
DEFAULT_OUTPUT_FILENAME = "ops-bots-code-dump.md"
USAGE_LOG_PATH = TMP_DIR / "context_usage.jsonl"

EXCLUDED_DIRS = {
    ".git", ".idea", ".vscode", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".venv", "venv", "tmp", "logs", "secrets", "dist", "build",
}

EXCLUDED_FILES_PATTERNS = [
    ".DS_Store", "*.pyc", "*~", "*.pid", ".*.pid", "*.log",
    "discord-bot-code-dump.md", "ops-bots-*-dump.md", "context-*.md",
    "onm_website_hugo_*_bundle.*", "credentials.json", "token*.json",
]

INCLUDE_PATTERNS = [
    "*.py", "*.pyi", "requirements.txt", "pyproject.toml", "pytest.ini",
    "AI.md", "README.md", "*.j2", "*.json", "*.yaml", "*.yml",
    "*.sh", "*.service", "*.env.example",
]

PEM_PRIVATE_KEY_RE = re.compile(r"-----BEGIN\s+(?:[A-Z0-9]+\s+)*PRIVATE KEY-----")
JSON_SECRET_VALUE_RE = re.compile(r'"(?:client_secret|refresh_token|private_key)"\s*:\s*"[^\s"]{16,}"', re.IGNORECASE)
PY_SECRET_ASSIGN_RE = re.compile(r'(?i)\b(?:client_secret|refresh_token|private_key)\s*=\s*["\'][A-Za-z0-9/+=._-]{16,}["\']')


def log(message: str) -> None:
    print(f"[CONTEXT GEN] {message}", file=sys.stderr)


def _style(text: str, code: str, enabled: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if enabled else text


def copy_file_to_clipboard(file_path: Path) -> tuple[bool, str]:
    if not sys.platform.startswith("linux"):
        return False, f"unsupported platform: {sys.platform}"
    uri = f"{file_path.resolve().as_uri()}\r\n".encode("utf-8")
    wl, x11 = bool(os.environ.get("WAYLAND_DISPLAY")), bool(os.environ.get("DISPLAY"))
    cmds: list[tuple[list[str], str]] = []
    if wl and shutil.which("wl-copy"):
        cmds.append((["wl-copy", "--type", "text/uri-list"], "wl-copy"))
    if x11 and shutil.which("xclip"):
        cmds.append((["xclip", "-selection", "clipboard", "-t", "text/uri-list", "-i"], "xclip"))
    if not cmds:
        if not wl and not x11:
            return False, "no display server (WAYLAND_DISPLAY/DISPLAY)"
        return False, f"install {'wl-clipboard' if wl else 'xclip'}"
    err = "unknown error"
    for cmd, lbl in cmds:
        try:
            r = subprocess.run(cmd, input=uri, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
            if r.returncode == 0:
                return True, lbl
            err = f"{lbl} exited with code {r.returncode}"
        except Exception as exc:
            err = f"{lbl} failed ({exc})"
    return False, err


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
        ref_lower = git_ref.lower()
        if ref_lower in ("dirty", "uncommitted", "wip"):
            cmd = ["git", "diff", "--name-only", "HEAD"]
        elif ref_lower == "yesterday":
            cmd = ["git", "log", "--since=24 hours ago", "--name-only", "--pretty=format:"]
        else:
            cmd = ["git", "diff", "--name-only", git_ref, "HEAD"]
        res = subprocess.run(cmd, capture_output=True, text=True, cwd=PROJECT_ROOT, check=True)
        changed = {line.strip() for line in res.stdout.splitlines() if line.strip()}

        status_res = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            capture_output=True, text=True, cwd=PROJECT_ROOT, check=True,
        )
        for line in status_res.stdout.splitlines():
            if len(line) > 3:
                path_part = line[3:].strip().strip('"')
                if " -> " in path_part:
                    path_part = path_part.split(" -> ")[-1].strip('"')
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


def get_git_status_summary() -> dict:
    info: dict = {"branch": None, "commit": None, "dirty_files": []}
    try:
        br = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=5, check=False)
        if br.returncode == 0:
            info["branch"] = br.stdout.strip()
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=5, check=False)
        if sha.returncode == 0:
            info["commit"] = sha.stdout.strip()
        st = subprocess.run(["git", "status", "--porcelain"], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=5, check=False)
        if st.returncode == 0:
            info["dirty_files"] = [ln[3:].strip() for ln in st.stdout.splitlines() if len(ln) > 3]
    except Exception:
        pass
    return info


def collect_diagnostics() -> dict:
    diag: dict = {"python": sys.version.split()[0], "git": get_git_status_summary()}

    pytest_bin = PROJECT_ROOT / ".venv" / "bin" / "pytest"
    pytest_cmd = [str(pytest_bin), "-q", "--tb=no"] if pytest_bin.is_file() else [sys.executable, "-m", "pytest", "-q", "--tb=no"]
    try:
        res = subprocess.run(pytest_cmd, cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=45, check=False)
        lines = [ln.strip() for ln in (res.stdout + "\n" + res.stderr).splitlines() if ln.strip()]
        diag["pytest"] = {"exit_code": res.returncode, "summary": lines[-1] if lines else ""}
    except Exception as exc:
        diag["pytest"] = {"exit_code": -1, "summary": str(exc)}

    try:
        import config
        from models.meta import load_entity_glossary

        meta_dir = Path(config.META_DIR)
        glossary_path = meta_dir / "entity_glossary.json"
        if glossary_path.is_file():
            g = load_entity_glossary(glossary_path, strict=True)
            diag["entity_glossary"] = {"valid": True, "entries": sum(1 for k in g if k != "known_non_persons")}
        cp_path = meta_dir / "cross_plane_state.json"
        if cp_path.is_file():
            cp = json.loads(cp_path.read_text(encoding="utf-8"))
            gen = cp.get("generated_at")
            age_h = None
            if gen:
                dt = datetime.fromisoformat(gen.replace("Z", "+00:00"))
                age_h = round((datetime.now(timezone.utc) - dt).total_seconds() / 3600, 1)
            diag["cross_plane_state"] = {
                "schema_version": cp.get("schema_version"),
                "age_hours": age_h,
                "website_orgs": (cp.get("website") or {}).get("organizations", {}).get("count"),
                "discord_humans": (cp.get("discord") or {}).get("human_members"),
            }
    except Exception as exc:
        diag["meta_error"] = str(exc)

    return diag


def build_diagnostics_section(diag: dict) -> str:
    lines = ["## RUNTIME & TEST DIAGNOSTICS", ""]
    git_meta = diag.get("git") or {}
    lines.append(f"- **Python:** `{diag.get('python')}` | **Branch:** `{git_meta.get('branch')}@{git_meta.get('commit')}` ({len(git_meta.get('dirty_files') or [])} dirty)")
    pt = diag.get("pytest") or {}
    lines.append(f"- **Pytest:** exit `{pt.get('exit_code')}` — `{pt.get('summary')}`")
    if "entity_glossary" in diag:
        eg = diag["entity_glossary"]
        lines.append(f"- **Entity Glossary:** valid={eg.get('valid')} ({eg.get('entries')} entries)")
    if "cross_plane_state" in diag:
        cp = diag["cross_plane_state"]
        lines.append(
            f"- **Cross-Plane State:** schema v{cp.get('schema_version')}, age={cp.get('age_hours')}h, "
            f"orgs={cp.get('website_orgs')}, discord_humans={cp.get('discord_humans')}"
        )
    if "meta_error" in diag:
        lines.append(f"- **Meta Check Warning:** `{diag['meta_error']}`")
    return "\n".join(lines) + "\n"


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
2. **Delivery format:**
   - **Targeted edits:** Emit one compact `python3 - <<'__PATCH_EOF__'` block asserting `count == 1` per anchor before writing any file (fail-fast atomic patching), chained with `&&`. **never** emit bare top-level `set -e` / `set -euo pipefail`.
   - **New files, small files (<80 lines), or heavy rewrites (>50% changed):** Write complete files via `cat <<'__OPS_FILE_EOF__' > path/to/file.py` inside a subshell (`(\nset -euo pipefail\n...\n)`).
   - **Large refactors (multi-turn splitting):** Keep any single response under **~1,200 lines (<= 8-10 files)**; partition larger changes into `pytest`-passing batches.
   - **Bulk data/config/state migrations:** Provide a Python 3 stdlib script (dry-run by default, `--apply` to write).
3. **Ops Bots conventions:**
   - **Layer separation:** `cogs/` -> `pipeline/` -> `services/` -> `models/`; Jinja2 prompts/reports live in `templates/` via `utils/template.py`.
   - **Async discipline:** Never block the `discord.py` event loop with sync I/O; wrap blocking work in `asyncio.to_thread(...)` or use `*_async` stores and `services/http.get_session()`.
   - **Config, auth & Discord utils:** Read settings/paths from `config.py`; enforce permissions with `utils/checks.require_clearance(...)`; resolve channels via `utils/discord_utils.resolve_text_channel(...)`.
   - **State vs. Cache & HITL:** Persistent state (`ONRState`, `MenuSession`) in `STATE_DIR`; disposable payloads in `CACHE_DIR`. AI summarization proposes updates to `meta/pending_review.json` and never silently mutates `threads_ledger.json`.
   - **Manifest & UI limits:** Update `core/manifest.py` (`BOTS`/`CORE_FILES`) when adding/renaming cogs, entrypoints, or dependencies. Keep `MenuButton` `custom_id` <= 100 chars.
4. **Verification & Commit:** Include concrete testing/verification steps (`.venv/bin/pytest -q`, `python -m py_compile`, relevant `ops/` checks) and end with a commit message stating **WHY** and **GOAL**."""

    return f"""# SYSTEM PROMPT & CONTEXT - ONM OPS BOTS

SCOPE: {scope_desc} (generated `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}` from `{PROJECT_ROOT.name}`).
TARGET: This bundle contains the **ONM Ops Bots** infrastructure codebase (`generate_context.py`), NOT an organizational history Context Engine bundle (which Scribe compiles at runtime via `context_engine/`, `/onm-context`, or `/onm-scribe`) and NOT the external Hugo website repository (`open-neuromorphic.github.io` is only a remote PR target for `onm-content-ops`).

STACK & ARCHITECTURE:
- Runtime: Python 3 + `discord.py` 2.4.0 (`GroupCog`, `DynamicItem` interactive menus) + Pydantic v2 (`pydantic-settings`) + `aiohttp` + Jinja2 + `BeautifulSoup4`/`lxml` + `Pillow` + Google Workspace APIs + `pytest`.
- Multi-bot suite (`core/manifest.py`, `core/bot_factory.py`):
  - `onm-scribe` (`run_onm_scribe.py`): server analytics/reporting (`pipeline/reporting/`) + AI Context Engine (`context_engine/`, `pipeline/summarize/`) + read-only ops inspection (`ops/discord_inspect.py`, `ops/sync_cross_plane.py`, `ops/reconcile_entities.py`).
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
        "> *Last 10 non-merge commits in this repository for change context and regression awareness.*",
        "",
    ]
    try:
        fmt = "--pretty=format:---COMMIT---%n%cd | [%h] %s"
        result = subprocess.run(
            ["git", "log", "--no-merges", "-n", "10", "--name-status", fmt, "--date=format:%Y-%m-%d %H:%M"],
            capture_output=True, text=True, cwd=PROJECT_ROOT, check=True,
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


def _append_usage_log(scope_label: str, mode: str, files_n: int, kb: float, ms: int, branch: str | None) -> None:
    try:
        USAGE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "branch": branch,
            "scope": scope_label,
            "mode": mode,
            "files": files_n,
            "kb": round(kb, 1),
            "ms": ms,
        }
        with USAGE_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except OSError:
        pass


def print_run_summary(
    output_path: Path,
    scope_label: str,
    mode: str,
    files_n: int,
    size_kb: float,
    est_tokens: int,
    ms: int,
    by_top_dir: dict[str, dict[str, int]],
    diagnostics: dict | None,
    clipboard_result: tuple[bool, str] | None,
) -> None:
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    bold = lambda s: _style(s, "1", color)
    dim = lambda s: _style(s, "2", color)
    cyan = lambda s: _style(s, "36", color)
    green = lambda s: _style(s, "32", color)
    yellow = lambda s: _style(s, "33", color)
    red = lambda s: _style(s, "31", color)

    git_meta = (diagnostics or {}).get("git") or get_git_status_summary()
    ref = f"{git_meta.get('branch') or '?'}@{git_meta.get('commit') or '?'}"
    try:
        disp = output_path.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        disp = str(output_path)

    print(f"\n{bold('ONM Ops Bots Context Bundle')}  [{cyan(scope_label)} / {mode.upper()}]  {dim(ref)}")
    print(f"  {dim('Output ')}  {disp}")
    print(f"  {dim('Stats  ')}  {bold(f'{size_kb:.1f} KB')}  |  ~{est_tokens:,} tokens  |  {files_n} files  |  {ms:,} ms")

    if by_top_dir:
        rows = sorted(by_top_dir.items(), key=lambda kv: kv[1]["bytes"], reverse=True)[:8]
        total_b = max(sum(v["bytes"] for v in by_top_dir.values()), 1)
        name_w = max(len(d) for d, _ in rows)
        print(f"\n  {bold('Breakdown')}")
        for d, info in rows:
            kb = info["bytes"] / 1024
            pct = info["bytes"] / total_b
            bar_n = max(1, round(pct * 16))
            bar = cyan("█" * bar_n) + dim("░" * (16 - bar_n))
            print(f"    {d:<{name_w}}  {info['files']:>3} files  {kb:>6.1f} KB  {bar}  {pct*100:>4.1f}%")

    if diagnostics:
        checks: list[str] = []
        pt = diagnostics.get("pytest")
        if pt is not None:
            ok = pt.get("exit_code") == 0
            checks.append(f"pytest={green('OK') if ok else red('FAIL')}")
        eg = diagnostics.get("entity_glossary")
        if eg is not None:
            checks.append(f"glossary={green(str(eg.get('entries')))}")
        cp = diagnostics.get("cross_plane_state")
        if cp is not None:
            age = cp.get("age_hours")
            lbl = yellow(f"{age}h") if (age is not None and age > 48) else green(f"{age}h")
            checks.append(f"cross_plane={lbl}")
        if checks:
            print(f"\n  {dim('Checks ')}  " + "  |  ".join(checks))

    if clipboard_result is not None:
        copied, detail = clipboard_result
        status = green(f"Copied file via {detail} (paste directly to attach)") if copied else yellow(f"Skipped ({detail})")
        print(f"  {dim('Clip   ')}  {status}")
    print()


def create_context_file(
    scope_dir: str | None = None,
    bot_name: str | None = None,
    since: str | None = None,
    with_git_history: bool = True,
    with_diagnostics: bool = True,
    out_path: str | None = None,
    exclude_tests: bool = False,
    mode: str = "code",
    clipboard: bool = True,
) -> Path:
    t0 = time.monotonic()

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

    diagnostics = collect_diagnostics() if with_diagnostics else None

    sections = [
        build_ai_directive(
            bot_name=bot_name, scope_dir=scope_dir, since=since, exclude_tests=exclude_tests, mode=mode
        ),
        build_directory_map(all_repo_files),
    ]
    if diagnostics:
        sections.append(build_diagnostics_section(diagnostics))
    if with_git_history:
        sections.append(build_git_history_section())

    sections.append("## CODEBASE SOURCE FILES\n")

    by_top_dir: dict[str, dict[str, int]] = defaultdict(lambda: {"files": 0, "bytes": 0})
    if not files_to_process:
        sections.append("> *No files matched the current scope and filter parameters.*\n")
    else:
        for file_path in files_to_process:
            relative_path = file_path.relative_to(PROJECT_ROOT).as_posix()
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
                top_dir = relative_path.split("/", 1)[0] if "/" in relative_path else "(root)"
                by_top_dir[top_dir]["files"] += 1
                by_top_dir[top_dir]["bytes"] += len(body.encode("utf-8"))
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

    ms = int((time.monotonic() - t0) * 1000)
    size_kb = target_output_file.stat().st_size / 1024
    est_tokens = len(final_output) // 4
    clip_res = copy_file_to_clipboard(target_output_file) if clipboard else None
    scope_label = bot_name or scope_dir or ("since:" + since if since else "all")
    branch = ((diagnostics or {}).get("git") or {}).get("branch")
    _append_usage_log(scope_label, mode, len(files_to_process), size_kb, ms, branch)
    print_run_summary(
        output_path=target_output_file,
        scope_label=scope_label,
        mode=mode,
        files_n=len(files_to_process),
        size_kb=size_kb,
        est_tokens=est_tokens,
        ms=ms,
        by_top_dir=dict(by_top_dir),
        diagnostics=diagnostics,
        clipboard_result=clip_res,
    )
    return target_output_file


def main() -> None:
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Generate an economical AI context bundle for the ONM Ops Bots codebase.",
        epilog=(
            "EXAMPLES:\n"
            "  .venv/bin/python generate_context.py                           # full repo (code mode)\n"
            "  .venv/bin/python generate_context.py --spec --no-tests         # Antigravity handoff spec\n"
            "  .venv/bin/python generate_context.py --bot onm-scribe --spec   # single-bot spec bundle\n"
            "  .venv/bin/python generate_context.py --since dirty             # uncommitted/untracked files\n"
        ),
    )
    parser.add_argument("--bot", type=str, default=None, choices=sorted(BOTS.keys()), help="Scope to a specific bot in core/manifest.py.")
    parser.add_argument("--dir", type=str, default=None, help="Scope context to a specific subdirectory.")
    parser.add_argument("--since", type=str, default=None, help="Only files changed since a git ref, 'yesterday', or 'dirty'.")
    parser.add_argument("--spec", action="store_true", help="Emit an Antigravity Handoff Spec directive instead of code patches.")
    parser.add_argument("--mode", choices=["code", "spec"], default=None, help="Alias for --spec ('code' or 'spec').")
    parser.add_argument("--no-tests", action="store_true", help="Exclude tests/ from bundled source files.")
    parser.add_argument("--git-history", action=argparse.BooleanOptionalAction, default=True, help="Include last 10 non-merge commits (default: on).")
    parser.add_argument("--with-git-history", action="store_true", dest="legacy_git_history", help=argparse.SUPPRESS)
    parser.add_argument("--diagnostics", action=argparse.BooleanOptionalAction, default=True, help="Include pytest + meta diagnostics snapshot (default: on).")
    parser.add_argument("--clipboard", action=argparse.BooleanOptionalAction, default=True, help="Copy output file URI to Linux clipboard (default: on).")
    parser.add_argument("-o", "--out", "--output", dest="out", type=str, default=None, help="Override output file path.")
    args = parser.parse_args()

    effective_mode = "spec" if (args.spec or args.mode == "spec") else "code"
    with_history = True if args.legacy_git_history else bool(args.git_history)

    create_context_file(
        scope_dir=args.dir,
        bot_name=args.bot,
        since=args.since,
        with_git_history=with_history,
        with_diagnostics=bool(args.diagnostics),
        out_path=args.out,
        exclude_tests=args.no_tests,
        mode=effective_mode,
        clipboard=bool(args.clipboard),
    )


if __name__ == "__main__":
    main()
