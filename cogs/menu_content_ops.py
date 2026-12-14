import asyncio
import logging
import uuid
from pathlib import Path
from typing import List, Tuple

import discord
from discord import app_commands
from discord.ext import commands
from pydantic import BaseModel

import config
from cogs.pr_automation import (
    build_staging_urls,
    format_draft_summary,
    run_override_draft_images,
    run_publish_draft,
    run_stage_issue_draft,
)
from models.github import GitHubIssue
from pipeline.pr_automation.generate_content import ContentDraft
from services.cache import get as cache_get, list_keys, put as cache_put
from services.github import get_issue_comments, search_issues
from utils.checks import require_clearance
from utils.discord_utils import report_error
from utils.menu_caching import fetch_with_cache
from utils.menu_framework import (
    ButtonSpec,
    MenuButton,
    MenuSession,
    ScreenSpec,
    WorkspaceProgress,
    append_status_banner,
    defer_workspace,
    dm_workspace_artifact,
    prepare_workspace_attachment,
    render_guide_screen,
    render_screen,
    session_store,
    update_menu_message,
)

logger = logging.getLogger(__name__)

CONTENT_OPS_GUIDES: dict[str, tuple[str, str]] = {
    "MAIN": (
        "Content Ops Home",
        "- **🌐 Website Issues:** Browse open tickets in `open-neuromorphic.github.io`, draft Hugo PRs with vision logo classification, preview staging builds, and publish PRs.\n"
        "- **📢 Comms Issues:** Browse and export open tickets in `communications`.\n"
        "- **🗂️ Staged Drafts:** Jump straight to PR drafts currently cached and pushed to staging.",
    ),
    "STAGED_DRAFTS": (
        "Pending Staged Drafts",
        "- Shows PR drafts generated from GitHub issues that have not yet been published to Production.\n"
        "- Click **View [ N ]** to inspect the staging preview, change selected images, or publish the Production PR.",
    ),
    "ISSUE_LIST": (
        "Repository Issue Browser",
        "- **📥 Export .md:** Collects all open issues and comments into a Markdown file attached directly inside this workspace.\n"
        "- **View [ N ]:** Opens the workstation for that issue. Website tickets show `📝 UNPROCESSED` or `🚀 STAGED`.",
    ),
    "ISSUE_DETAIL": (
        "Issue Workstation & PR Lifecycle",
        "- **✨ Generate PR / 🔄 Regenerate:** Fetches the issue + comments, runs the LLM & vision check, caches the `.md` draft, and pushes to the staging branch.\n"
        "- **🖼️ Override Images:** Pick or clear discovered candidate images (`logo_primary`, `logo_dark_variant`) and re-push staging.\n"
        "- **✅ Publish PR:** Opens the Production Pull Request from the staging branch and clears temporary draft cache.",
    ),
    "IMAGE_OVERRIDE": (
        "Image Candidate Selector",
        "- Toggle up to **2** image candidates (`1st = logo_primary`, `2nd = logo_dark_variant`).\n"
        "- Click **🚀 Apply & Update Staging** to re-push staging with your manual selection, or **🗑️ Clear Images** to remove logos.",
    ),
}


class CachedIssueList(BaseModel):
    issues: List[GitHubIssue]


def _get_number_text(index: int) -> str:
    return f"[ {index + 1} ]"


def _consume_banner(session: MenuSession) -> str | None:
    banner = session.status_banner
    session.status_banner = None
    return banner


def _load_all_staged_drafts() -> list[Tuple[str, int, ContentDraft]]:
    prefix = f"{config.PROD_REPO_OWNER}-{config.PROD_REPO_NAME}-"
    items: list[Tuple[str, int, ContentDraft]] = []
    for key in list_keys(subdir="pr_drafts"):
        if not key.endswith(".json"):
            continue
        draft_id = key[:-5]
        try:
            path = cache_get(key, subdir="pr_drafts")
            draft = ContentDraft.model_validate_json(path.read_text(encoding="utf-8"))
            issue_str = draft_id[len(prefix):].split("_", 1)[0] if draft_id.startswith(prefix) else draft.branch_name.split("-")[-1]
            issue_num = int(issue_str) if issue_str.isdigit() else 0
            items.append((draft_id, issue_num, draft))
        except Exception:
            continue
    items.sort(key=lambda t: t[2].generated_at, reverse=True)
    return items


def _load_issue_draft_map(owner: str, repo: str) -> dict[int, Tuple[str, ContentDraft]]:
    prefix = f"{owner}-{repo}-"
    draft_map: dict[int, Tuple[str, ContentDraft]] = {}
    for key in list_keys(subdir="pr_drafts"):
        if not (key.startswith(prefix) and key.endswith(".json")):
            continue
        rest = key[len(prefix):-5]
        issue_str = rest.split("_", 1)[0]
        if not issue_str.isdigit():
            continue
        try:
            cached_path = cache_get(key, subdir="pr_drafts")
            draft = ContentDraft.model_validate_json(cached_path.read_text(encoding="utf-8"))
            draft_map[int(issue_str)] = (key[:-5], draft)
        except Exception:
            continue
    return draft_map


def _get_draft_for_issue(owner: str, repo: str, issue_num: int) -> Tuple[str | None, ContentDraft | None]:
    prefix = f"{owner}-{repo}-{issue_num}_"
    for key in list_keys(subdir="pr_drafts"):
        if key.startswith(prefix) and key.endswith(".json"):
            try:
                cached_path = cache_get(key, subdir="pr_drafts")
                draft = ContentDraft.model_validate_json(cached_path.read_text(encoding="utf-8"))
                return key[:-5], draft
            except Exception:
                pass
    return None, None


async def _fetch_repo_issues(repo: str) -> CachedIssueList:
    issues = await search_issues(f"repo:{config.PROD_REPO_OWNER}/{repo} is:issue is:open")
    return CachedIssueList(issues=issues)


async def handle_main_screen(interaction: discord.Interaction, session: MenuSession, p: str = None):
    session.current_screen = "MAIN"
    banner = _consume_banner(session)
    await session_store.put_async(session.session_id, session)

    drafts = await asyncio.to_thread(_load_all_staged_drafts)
    draft_count = len(drafts)

    content = (
        "🌐 **Content Ops Workspace**\n\n"
        f"**Website Repo (`{config.PROD_REPO_NAME}`):** Browse tickets, stage Hugo PRs, override images, publish.\n"
        f"**Comms Repo (`communications`):** Browse & export open tickets.\n"
        f"**Pending Staged PR Drafts:** `{draft_count}`"
    )
    content = append_status_banner(content, banner)

    spec = ScreenSpec(
        content=content,
        embed=None,
        attachments=[],
        clear_attachments=True,
        buttons=[
            ButtonSpec(
                label="🌐 Website Issues",
                action="list_repo",
                payload=config.PROD_REPO_NAME,
                style=discord.ButtonStyle.primary,
                row=0,
            ),
            ButtonSpec(
                label="📢 Comms Issues",
                action="list_repo",
                payload="communications",
                style=discord.ButtonStyle.primary,
                row=0,
            ),
            ButtonSpec(
                label=f"🗂️ Staged Drafts ({draft_count})",
                action="nav_drafts",
                style=discord.ButtonStyle.success if draft_count > 0 else discord.ButtonStyle.secondary,
                row=0,
            ),
            ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=1),
            ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=1),
        ],
    )
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_nav_drafts(interaction: discord.Interaction, session: MenuSession, p: str = None):
    session.current_screen = "STAGED_DRAFTS"
    banner = _consume_banner(session)
    drafts = await asyncio.to_thread(_load_all_staged_drafts)

    session.data_context["staged_lookup"] = {
        str(idx): {"draft_id": d_id, "issue_num": issue_num}
        for idx, (d_id, issue_num, _) in enumerate(drafts[:5])
    }
    await session_store.put_async(session.session_id, session)

    content = "🌐 **Content Ops  ›  Pending Staged Drafts**\n\n"
    if not drafts:
        content += "*No staged PR drafts found in cache.*"
    else:
        for idx, (d_id, issue_num, draft) in enumerate(drafts[:5]):
            content += (
                f"**{_get_number_text(idx)}** **#{issue_num}: {draft.pr_title}**\n"
                f"└ Target: `{draft.target_path}` | By `@{draft.author_discord_handle}` | `{d_id}`\n\n"
            )
    content = append_status_banner(content, banner)

    buttons = [
        ButtonSpec(label="◀ Home", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔄 Refresh", action="nav_drafts", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
    ]
    for idx, (_, issue_num, _) in enumerate(drafts[:5]):
        if issue_num:
            buttons.append(
                ButtonSpec(
                    label=f"View {_get_number_text(idx)}",
                    action="view_draft",
                    payload=str(idx),
                    style=discord.ButtonStyle.success,
                    row=1,
                )
            )

    spec = ScreenSpec(content=content, embed=None, attachments=[], clear_attachments=True, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_view_draft(interaction: discord.Interaction, session: MenuSession, p: str = None):
    lookup = session.data_context.get("staged_lookup", {})
    entry = lookup.get(p or "")
    if not entry:
        session.status_banner = "ℹ️ Selected draft is no longer cached."
        return await handle_nav_drafts(interaction, session)
    session.data_context["current_repo"] = config.PROD_REPO_NAME
    await handle_view_issue(interaction, session, str(entry["issue_num"]))


async def render_issue_list(
    interaction: discord.Interaction,
    session: MenuSession,
    force_refresh: bool = False,
    attachments: list | None = None,
):
    await defer_workspace(interaction)
    repo = session.data_context.get("current_repo", config.PROD_REPO_NAME)
    data = await fetch_with_cache(f"issues_{repo}", lambda: _fetch_repo_issues(repo), CachedIssueList, 300, force_refresh)
    draft_map = await asyncio.to_thread(_load_issue_draft_map, config.PROD_REPO_OWNER, repo)

    issues = data.issues
    items_per_page = 5
    max_page = max(0, (len(issues) - 1) // items_per_page)
    session.page = max(0, min(session.page, max_page))
    session.current_screen = "ISSUE_LIST"
    banner = _consume_banner(session)
    await session_store.put_async(session.session_id, session)

    start_idx = session.page * items_per_page
    page_issues = issues[start_idx:start_idx + items_per_page]

    content = f"🌐 **Content Ops  ›  `{repo}` Issues** (Page {session.page + 1}/{max_page + 1})\n\n"
    if not issues:
        content += "*No open issues found.*"
    else:
        for idx, issue in enumerate(page_issues):
            has_draft = issue.number in draft_map
            if repo == config.PROD_REPO_NAME:
                state_tag = "🚀 **STAGED**" if has_draft else "📝 *UNPROCESSED*"
            else:
                state_tag = "📋 *TICKET*"
            author_login = issue.user.login if issue.user else "ghost"
            content += f"**{_get_number_text(idx)}** **#{issue.number}: {issue.title}**\n"
            content += f"└ State: {state_tag} | 👤 @{author_login} | 💬 {issue.comments} comments\n\n"

    content = append_status_banner(content, banner)

    has_export_artifact = bool(
        session.last_artifact_path
        and Path(session.last_artifact_path).exists()
        and Path(session.last_artifact_path).name == f"{repo}_issues.md"
    )

    buttons = [
        ButtonSpec(label="◀ Home", action="nav_main", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔄 Refresh", action="refresh_issues", style=discord.ButtonStyle.primary, row=0),
        ButtonSpec(label="📥 Export .md", action="export_issues", style=discord.ButtonStyle.success, row=0),
        ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
        ButtonSpec(label="◀ Prev", action="page_prev", style=discord.ButtonStyle.secondary, row=1, disabled=(session.page == 0)),
        ButtonSpec(label="Next ▶", action="page_next", style=discord.ButtonStyle.secondary, row=1, disabled=(session.page >= max_page)),
    ]
    if has_export_artifact:
        buttons.append(ButtonSpec(label="📩 Also DM Me", action="dm_artifact", style=discord.ButtonStyle.secondary, row=1))

    for idx, issue in enumerate(page_issues):
        buttons.append(
            ButtonSpec(
                label=f"View {_get_number_text(idx)}",
                action="view_issue",
                payload=str(issue.number),
                style=discord.ButtonStyle.success,
                row=2,
            )
        )

    spec = ScreenSpec(
        content=content,
        embed=None,
        attachments=attachments or [],
        clear_attachments=True,
        buttons=buttons,
    )
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_list_repo(interaction: discord.Interaction, session: MenuSession, p: str = None):
    if p:
        session.data_context["current_repo"] = p
    session.page = 0
    await render_issue_list(interaction, session)


async def handle_page_next(i: discord.Interaction, s: MenuSession, p: str = None):
    s.page += 1
    await render_issue_list(i, s)


async def handle_page_prev(i: discord.Interaction, s: MenuSession, p: str = None):
    s.page -= 1
    await render_issue_list(i, s)


async def handle_refresh_issues(i: discord.Interaction, s: MenuSession, p: str = None):
    await render_issue_list(i, s, force_refresh=True)


async def handle_export_issues(interaction: discord.Interaction, session: MenuSession, p: str = None):
    repo = session.data_context.get("current_repo", config.PROD_REPO_NAME)
    progress = WorkspaceProgress(
        interaction,
        session,
        ["Fetch open GitHub issues", "Fetch comments & build Markdown"],
        f"Content Ops  ›  Export {repo}",
    )
    await progress.update(0, "🟦", force=True)

    try:
        issues = await search_issues(f"repo:{config.PROD_REPO_OWNER}/{repo} is:issue is:open")
        await progress.update(0, "🟩")
        await progress.update(1, "🟦", detail=f"0/{len(issues)} issues", force=True)

        md = [f"# Open Issues Export for `{repo}`\n"]
        for idx, issue in enumerate(issues, start=1):
            author_login = issue.user.login if issue.user else "Unknown"
            md.append(f"## #{issue.number}: {issue.title}\nAuthor: @{author_login}\n### Description\n{issue.body or '...'}")
            if issue.comments > 0:
                comments = await get_issue_comments(config.PROD_REPO_OWNER, repo, issue.number)
                md.append(f"### Comments ({len(comments)})")
                for c in comments:
                    c_author = c.user.login if c.user else "Unknown"
                    md.append(f"**@{c_author}:** {c.body}")
            md.append("---\n")
            if idx % 5 == 0:
                await progress.update(1, "🟦", detail=f"{idx}/{len(issues)} issues")

        out_path = await asyncio.to_thread(cache_put, f"{repo}_issues.md", "\n".join(md), "menu_data")
        await progress.update(1, "🟩")

        session.last_artifact_path = str(out_path)
        session.last_artifact_name = out_path.name
        file_obj, _, _, attach_err = await prepare_workspace_attachment(out_path)
        session.status_banner = f"✅ Exported `{len(issues)}` open issue(s) into `{out_path.name}`."
        if attach_err:
            session.status_banner += f"\n⚠️ {attach_err}"

        await render_issue_list(interaction, session, attachments=[file_obj] if file_obj else [])
    except Exception as e:
        session.status_banner = f"❌ Export failed: {e}"
        await render_issue_list(interaction, session)


async def handle_view_issue(
    interaction: discord.Interaction,
    session: MenuSession,
    p: str = None,
    attachments: list | None = None,
):
    repo = session.data_context.get("current_repo", config.PROD_REPO_NAME)
    issue_num_str = p or session.data_context.get("current_issue")
    if not issue_num_str:
        return await render_issue_list(interaction, session)

    path = cache_get(f"issues_{repo}.json", subdir="menu_data")
    if path:
        data = CachedIssueList.model_validate_json(await asyncio.to_thread(path.read_text, encoding="utf-8"))
    else:
        data = await fetch_with_cache(f"issues_{repo}", lambda: _fetch_repo_issues(repo), CachedIssueList, 300, True)

    issue = next((i for i in data.issues if str(i.number) == str(issue_num_str)), None)
    if not issue:
        data = await fetch_with_cache(f"issues_{repo}", lambda: _fetch_repo_issues(repo), CachedIssueList, 300, True)
        issue = next((i for i in data.issues if str(i.number) == str(issue_num_str)), None)
    if not issue:
        session.status_banner = f"❌ Issue #{issue_num_str} was not found among open `{repo}` issues."
        return await render_issue_list(interaction, session)

    session.data_context["current_issue"] = str(issue.number)
    session.current_screen = "ISSUE_DETAIL"
    banner = _consume_banner(session)

    draft_id, draft = await asyncio.to_thread(_get_draft_for_issue, config.PROD_REPO_OWNER, repo, issue.number)
    state = "STAGED" if draft else "UNPROCESSED"

    if draft and draft_id:
        session.data_context.setdefault("draft_map", {})[str(issue.number)] = draft_id
        preview_url, actions_url = build_staging_urls(draft)
        summary_block = format_draft_summary(
            draft, draft_id, str(issue.number), preview_url, actions_url, include_cli_hints=False
        )
        content = f"🌐 **Content Ops  ›  `{repo}`  ›  #{issue.number}**\n**State:** `🚀 STAGED`\n\n{summary_block}"
    else:
        body = (issue.body or "No description provided.")[:700]
        content = (
            f"🌐 **Content Ops  ›  `{repo}`  ›  #{issue.number}**\n"
            f"**Title:** {issue.title}\n"
            f"**State:** `📝 {state}`\n\n"
            f"**Description:**\n```text\n{body}\n```"
        )

    if repo != config.PROD_REPO_NAME:
        content += f"\n\n*Automated Hugo PR drafting is only enabled for `{config.PROD_REPO_NAME}`.*"

    content = append_status_banner(content, banner)
    await session_store.put_async(session.session_id, session)

    buttons = [
        ButtonSpec(label="◀ List", action="list_repo", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🔗 GitHub", action="noop", url=issue.html_url, row=0),
        ButtonSpec(label="🔄 Refresh", action="view_issue", payload=str(issue.number), style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
    ]

    if repo == config.PROD_REPO_NAME:
        if not draft:
            buttons.append(
                ButtonSpec(label="✨ Generate PR", action="generate_draft", payload=str(issue.number), style=discord.ButtonStyle.success, row=1)
            )
        else:
            buttons.append(
                ButtonSpec(label="✅ Publish PR", action="approve_draft", payload=str(issue.number), style=discord.ButtonStyle.success, row=1)
            )
            buttons.append(
                ButtonSpec(label="🔄 Regenerate", action="generate_draft", payload=str(issue.number), style=discord.ButtonStyle.danger, row=1)
            )
            if draft.discovered_candidates:
                buttons.append(
                    ButtonSpec(label="🖼️ Override Images", action="nav_images", payload=str(issue.number), style=discord.ButtonStyle.secondary, row=1)
                )
            draft_md = cache_get(f"{draft_id}.md", subdir="pr_drafts")
            if draft_md:
                session.last_artifact_path = str(draft_md)
                session.last_artifact_name = f"issue_{issue.number}_draft.md"
                await session_store.put_async(session.session_id, session)
                buttons.append(
                    ButtonSpec(label="📩 DM Draft .md", action="dm_artifact", style=discord.ButtonStyle.secondary, row=2)
                )

    spec = ScreenSpec(
        content=content,
        embed=None,
        attachments=attachments or [],
        clear_attachments=True,
        buttons=buttons,
    )
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_generate_draft(interaction: discord.Interaction, session: MenuSession, p: str = None):
    repo = session.data_context.get("current_repo", config.PROD_REPO_NAME)
    issue_str = p or session.data_context.get("current_issue")
    if repo != config.PROD_REPO_NAME:
        session.status_banner = f"❌ PR draft generation is only supported for `{config.PROD_REPO_NAME}`."
        return await handle_view_issue(interaction, session, issue_str)

    if not issue_str or not str(issue_str).isdigit():
        session.status_banner = "❌ Invalid issue number."
        return await render_issue_list(interaction, session)

    issue_num = int(issue_str)
    steps = ["Fetch Issue & Comments", "Run LLM & Vision Check", "Push Draft to Staging"]
    progress = WorkspaceProgress(interaction, session, steps, f"PR Automation  ›  Issue #{issue_num}")
    await progress.update(0, "🟦", force=True)

    try:
        draft, draft_id, _, _ = await run_stage_issue_draft(
            config.PROD_REPO_OWNER,
            repo,
            issue_num,
            interaction.user.name,
            progress_cb=progress.update,
        )
        session.data_context.setdefault("draft_map", {})[str(issue_num)] = draft_id
        draft_md = cache_get(f"{draft_id}.md", subdir="pr_drafts")
        attachments = []
        if draft_md:
            session.last_artifact_path = str(draft_md)
            session.last_artifact_name = f"issue_{issue_num}_draft.md"
            file_obj, _, _, _ = await prepare_workspace_attachment(draft_md, f"issue_{issue_num}_draft.md")
            if file_obj:
                attachments.append(file_obj)

        session.status_banner = f"✅ Staged draft `{draft_id}`! Inspect the links & attached Markdown before clicking **✅ Publish PR**."
        await handle_view_issue(interaction, session, str(issue_num), attachments=attachments)
    except Exception as e:
        logger.exception(f"PR generation failed for #{issue_num}: {e}")
        session.status_banner = f"❌ PR generation failed: {e}"
        await handle_view_issue(interaction, session, str(issue_num))


async def handle_approve_draft(interaction: discord.Interaction, session: MenuSession, p: str = None):
    repo = session.data_context.get("current_repo", config.PROD_REPO_NAME)
    issue_str = p or session.data_context.get("current_issue")
    if repo != config.PROD_REPO_NAME:
        session.status_banner = f"❌ PR publishing is only supported for `{config.PROD_REPO_NAME}`."
        return await handle_view_issue(interaction, session, issue_str)

    draft_id = None
    if issue_str:
        draft_id = session.data_context.get("draft_map", {}).get(issue_str)
        if not draft_id and str(issue_str).isdigit():
            draft_id, _ = await asyncio.to_thread(_get_draft_for_issue, config.PROD_REPO_OWNER, repo, int(issue_str))
        if not draft_id:
            draft_id = issue_str

    if not draft_id:
        session.status_banner = "❌ Draft not found in session or cache."
        return await handle_view_issue(interaction, session, issue_str)

    progress = WorkspaceProgress(
        interaction,
        session,
        ["Open Cross-Repo Production PR & Clear Draft Cache"],
        f"Publishing Draft `{draft_id}`",
    )
    await progress.update(0, "🟦", force=True)

    try:
        _, status_msg = await run_publish_draft(draft_id)
        await progress.update(0, "🟩")
        if issue_str:
            session.data_context.get("draft_map", {}).pop(str(issue_str), None)
        session.last_artifact_path = None
        session.last_artifact_name = None
        session.status_banner = status_msg
    except Exception as e:
        logger.exception(f"PR publish failed for {draft_id}: {e}")
        session.status_banner = f"❌ Publish PR failed: {e}"

    await handle_view_issue(interaction, session, issue_str)


async def handle_nav_images(interaction: discord.Interaction, session: MenuSession, p: str = None):
    issue_str = p or session.data_context.get("current_issue")
    repo = session.data_context.get("current_repo", config.PROD_REPO_NAME)
    if not issue_str or not str(issue_str).isdigit():
        return await render_issue_list(interaction, session)

    draft_id, draft = await asyncio.to_thread(_get_draft_for_issue, config.PROD_REPO_OWNER, repo, int(issue_str))
    if not draft or not draft_id:
        session.status_banner = "❌ No staged draft found for this issue."
        return await handle_view_issue(interaction, session, issue_str)

    session.current_screen = "IMAGE_OVERRIDE"
    session.data_context["current_issue"] = str(issue_str)
    if session.data_context.get("img_sel_issue") != str(issue_str):
        session.data_context["img_sel_issue"] = str(issue_str)
        current_urls = {a.source_url for a in draft.image_assets}
        session.data_context["img_sel"] = [
            c.candidate_id for c in draft.discovered_candidates if c.url in current_urls
        ][:2]

    selected: list[str] = session.data_context.get("img_sel", [])
    banner = _consume_banner(session)
    await session_store.put_async(session.session_id, session)

    lines = [
        f"🌐 **Content Ops  ›  #{issue_str}  ›  Select Images**",
        f"*Selected (`1st = primary`, `2nd = dark variant`):* `{', '.join(selected) if selected else 'None'}`\n",
    ]
    for c in draft.discovered_candidates[:8]:
        mark = "✅" if c.candidate_id in selected else "⬜"
        lines.append(f"{mark} `{c.candidate_id}` ({c.source_location}) — <{c.url}>")

    content = append_status_banner("\n".join(lines), banner)

    buttons = [
        ButtonSpec(label="◀ Back to Issue", action="view_issue", payload=str(issue_str), style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="🗑️ Clear Images", action="img_clear", payload=str(issue_str), style=discord.ButtonStyle.danger, row=0),
        ButtonSpec(label="❓ Guide", action="guide_show", style=discord.ButtonStyle.secondary, row=0),
        ButtonSpec(label="❌ Close", action="close_session", style=discord.ButtonStyle.danger, row=0),
    ]
    for idx, c in enumerate(draft.discovered_candidates[:8]):
        row = 1 if idx < 4 else 2
        is_sel = c.candidate_id in selected
        buttons.append(
            ButtonSpec(
                label=f"{'✓ ' if is_sel else ''}{c.candidate_id}",
                action="img_toggle",
                payload=f"{issue_str}:{c.candidate_id}",
                style=discord.ButtonStyle.primary if is_sel else discord.ButtonStyle.secondary,
                row=row,
            )
        )
    buttons.append(
        ButtonSpec(
            label="🚀 Apply & Update Staging",
            action="img_apply",
            payload=str(issue_str),
            style=discord.ButtonStyle.success,
            row=3,
            disabled=(len(selected) == 0),
        )
    )

    spec = ScreenSpec(content=content, embed=None, attachments=[], clear_attachments=True, buttons=buttons)
    await update_menu_message(interaction, spec, render_screen(session, spec))


async def handle_img_toggle(interaction: discord.Interaction, session: MenuSession, p: str = None):
    if not p or ":" not in p:
        return await handle_nav_images(interaction, session)
    issue_str, cid = p.split(":", 1)
    selected: list[str] = list(session.data_context.get("img_sel", []))
    if cid in selected:
        selected.remove(cid)
    else:
        if len(selected) >= 2:
            selected.pop(0)
        selected.append(cid)
    session.data_context["img_sel"] = selected
    await handle_nav_images(interaction, session, issue_str)


async def handle_img_clear(interaction: discord.Interaction, session: MenuSession, p: str = None):
    await _apply_image_selection(interaction, session, p, ["clear"])


async def handle_img_apply(interaction: discord.Interaction, session: MenuSession, p: str = None):
    selected: list[str] = list(session.data_context.get("img_sel", []))
    if not selected:
        session.status_banner = "⚠️ Select at least one candidate or click **Clear Images**."
        return await handle_nav_images(interaction, session, p)
    await _apply_image_selection(interaction, session, p, selected)


async def _apply_image_selection(
    interaction: discord.Interaction,
    session: MenuSession,
    issue_str: str | None,
    candidate_ids: list[str],
):
    repo = session.data_context.get("current_repo", config.PROD_REPO_NAME)
    if not issue_str or not str(issue_str).isdigit():
        return await render_issue_list(interaction, session)

    draft_id, _ = await asyncio.to_thread(_get_draft_for_issue, config.PROD_REPO_OWNER, repo, int(issue_str))
    if not draft_id:
        session.status_banner = "❌ Staged draft not found in cache."
        return await handle_view_issue(interaction, session, issue_str)

    progress = WorkspaceProgress(
        interaction,
        session,
        ["Download & Verify Images", "Push Updated Branch to Staging"],
        f"Content Ops  ›  Update Images (#{issue_str})",
    )
    await progress.update(0, "🟦", force=True)
    try:
        await run_override_draft_images(draft_id, candidate_ids, progress_cb=progress.update)
        session.status_banner = f"✅ Updated images ({', '.join(candidate_ids)}) and re-pushed staging."
    except Exception as e:
        session.status_banner = f"❌ Image override failed: {e}"

    await handle_view_issue(interaction, session, issue_str)


async def handle_dm_artifact(interaction: discord.Interaction, session: MenuSession, p: str = None):
    _, msg = await dm_workspace_artifact(interaction, session)
    session.status_banner = msg
    if session.current_screen == "ISSUE_DETAIL":
        await handle_view_issue(interaction, session)
    else:
        await render_issue_list(interaction, session)


async def handle_guide_show(interaction: discord.Interaction, session: MenuSession, p: str = None):
    key = session.current_screen if session.current_screen in CONTENT_OPS_GUIDES else "MAIN"
    title, body = CONTENT_OPS_GUIDES[key]
    await render_guide_screen(interaction, session, title, body)


SCREEN_HANDLERS = {
    "MAIN": handle_main_screen,
    "STAGED_DRAFTS": handle_nav_drafts,
    "ISSUE_LIST": render_issue_list,
    "ISSUE_DETAIL": handle_view_issue,
    "IMAGE_OVERRIDE": handle_nav_images,
}


async def handle_guide_back(interaction: discord.Interaction, session: MenuSession, p: str = None):
    target = session.previous_screen or "MAIN"
    handler = SCREEN_HANDLERS.get(target, handle_main_screen)
    await handler(interaction, session)


class ContentOpsMenuCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.bot.add_dynamic_items(MenuButton)
        if not hasattr(self.bot, "menu_registry"):
            self.bot.menu_registry = {}
        self.bot.menu_registry.update({
            "nav_main": handle_main_screen,
            "nav_drafts": handle_nav_drafts,
            "list_repo": handle_list_repo,
            "page_next": handle_page_next,
            "page_prev": handle_page_prev,
            "refresh_issues": handle_refresh_issues,
            "export_issues": handle_export_issues,
            "view_issue": handle_view_issue,
            "view_draft": handle_view_draft,
            "generate_draft": handle_generate_draft,
            "approve_draft": handle_approve_draft,
            "nav_images": handle_nav_images,
            "img_toggle": handle_img_toggle,
            "img_clear": handle_img_clear,
            "img_apply": handle_img_apply,
            "dm_artifact": handle_dm_artifact,
            "guide_show": handle_guide_show,
            "guide_back": handle_guide_back,
        })

    @app_commands.command(name="onm-content-ops", description="Content Ops Control Panel.")
    @require_clearance("volunteer_technical", guild_only=True)
    async def ops_menu(self, interaction: discord.Interaction):
        try:
            session = MenuSession(session_id=str(uuid.uuid4())[:8], bot_id="onm-content-ops", owner_id=interaction.user.id)
            await session_store.put_async(session.session_id, session)
            await defer_workspace(interaction)
            await handle_main_screen(interaction, session)
        except Exception as e:
            await report_error(interaction, e, "Failed to launch Content Ops menu")


async def setup(bot: commands.Bot):
    await bot.add_cog(ContentOpsMenuCog(bot))
