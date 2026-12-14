import asyncio
import json
import logging
import re
from typing import Awaitable, Callable

import discord
from discord import app_commands
from discord.ext import commands

import config
from pipeline.pr_automation.fetch_issue import fetch_issue_context
from pipeline.pr_automation.generate_content import ContentDraft, generate_draft
from pipeline.pr_automation.override_images import apply_image_override
from pipeline.pr_automation.submit_pr import calculate_preview_path, open_production_pr, push_draft_to_staging
from services.cache import get as cache_get, invalidate as cache_invalidate, list_keys, put as cache_put
from utils.checks import require_clearance
from utils.discord_utils import ProgressIndicator, report_error

logger = logging.getLogger(__name__)


def build_staging_urls(draft: ContentDraft) -> tuple[str, str]:
    staging_owner = config.STAGING_REPO_OWNER
    staging_repo = config.STAGING_REPO_NAME
    url_path = calculate_preview_path(draft.target_path, draft.content)
    preview_url = f"https://{staging_owner}.github.io/{staging_repo}/{url_path}"
    actions_url = f"https://github.com/{staging_owner}/{staging_repo}/actions"
    return preview_url, actions_url


def format_draft_summary(
    draft: ContentDraft,
    draft_id: str,
    issue_num: str,
    preview_url: str,
    actions_url: str,
    include_cli_hints: bool = True,
) -> str:
    lines = [
        f"**Draft Staged for Issue #{issue_num}** (`{draft_id}`)",
        f"**Target Path:** `{draft.target_path}`",
        f"**PR Title:** {draft.pr_title}",
        "",
        f"🌐 **Live Staging Preview:** <{preview_url}> *(May take 1-2 mins to build)*",
        f"⚙️ **Build Progress:** <{actions_url}>",
        "",
    ]

    if draft.target_path.endswith("_index.md") or draft.target_path == "content/index.md":
        lines.append("🚨 **WARNING:** This PR targets a Core Routing/Index file. Review extremely carefully.\n")

    lines.append(
        "⚠️ **SECURITY WARNING:** Generated from a public GitHub issue. "
        "**Manually check the diff before publishing** to ensure no prompt-injected HTML/Markdown (`<script>`, etc.)."
    )

    if draft.image_assets:
        lines.append("\n**🖼️ Images Accepted:**")
        for asset in draft.image_assets:
            lines.append(f"✅ `{asset.role}` → `{asset.target_path}`")

    if draft.image_warnings:
        lines.append("\n**⚠️ Image Warnings/Notes:**")
        for w in draft.image_warnings:
            lines.append(f"- {w}")

    if draft.discovered_candidates and not draft.image_assets:
        lines.append("\n**🔍 Discovered Candidates (None Accepted):**")
        for c in draft.discovered_candidates:
            lines.append(f"- `{c.candidate_id}`: <{c.url}>")

    if include_cli_hints:
        lines.append(
            f"\n---\n**Next Steps:**\n"
            f"- Publish PR: `/onm-pr approve draft_id:{draft_id}`\n"
            f"- Change images: `/onm-pr set-images draft_id:{draft_id} candidate_ids:img_X`"
        )

    return "\n".join(lines)


async def run_stage_issue_draft(
    owner: str,
    repo: str,
    issue_num: int,
    author_discord_handle: str,
    progress_cb: Callable[[int, str], Awaitable[None]] | None = None,
) -> tuple[ContentDraft, str, str, str]:
    if progress_cb:
        await progress_cb(0, "🟦")
    issue_context = await fetch_issue_context(owner, repo, issue_num)
    if progress_cb:
        await progress_cb(0, "🟩")
        await progress_cb(1, "🟦")

    draft = await generate_draft(issue_context)
    draft.author_discord_handle = author_discord_handle
    draft_id = f"{draft.issue_ref}_{draft.generated_at}"

    await asyncio.to_thread(cache_put, f"{draft_id}.json", draft.model_dump_json(indent=2), "pr_drafts")
    await asyncio.to_thread(cache_put, f"{draft_id}.md", draft.content, "pr_drafts")

    if progress_cb:
        await progress_cb(1, "🟩")
        await progress_cb(2, "🟦")

    preview_url, actions_url = await push_draft_to_staging(draft)
    if progress_cb:
        await progress_cb(2, "🟩")

    return draft, draft_id, preview_url, actions_url


async def run_override_draft_images(
    draft_id: str,
    candidate_ids: list[str],
    progress_cb: Callable[[int, str], Awaitable[None]] | None = None,
) -> tuple[ContentDraft, str, str]:
    if progress_cb:
        await progress_cb(0, "🟦")
    draft = await apply_image_override(draft_id, candidate_ids)
    if progress_cb:
        await progress_cb(0, "🟩")
        await progress_cb(1, "🟦")
    preview_url, actions_url = await push_draft_to_staging(draft)
    if progress_cb:
        await progress_cb(1, "🟩")
    return draft, preview_url, actions_url


async def run_publish_draft(draft_id: str) -> tuple[ContentDraft, str]:
    draft_file = await asyncio.to_thread(cache_get, f"{draft_id}.json", "pr_drafts")
    if not draft_file:
        raise ValueError(f"Draft `{draft_id}` not found in cache.")

    raw_json = await asyncio.to_thread(draft_file.read_text, encoding="utf-8")
    draft = ContentDraft.model_validate_json(raw_json)
    status_msg = await open_production_pr(draft)

    await asyncio.to_thread(cache_invalidate, f"{draft_id}.json", "pr_drafts")
    await asyncio.to_thread(cache_invalidate, f"{draft_id}.md", "pr_drafts")
    for asset in draft.image_assets:
        await asyncio.to_thread(cache_invalidate, f"{draft.issue_ref}_{asset.cache_key}", "pr_drafts")

    return draft, status_msg


class PRAutomationCog(commands.GroupCog, group_name="onm-pr", group_description="GitHub PR Automation"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        logger.info("PRAutomationCog loaded.")

    async def _send_preview_dm(
        self,
        interaction: discord.Interaction,
        draft: ContentDraft,
        draft_id: str,
        issue_num: str,
        preview_url: str,
        actions_url: str,
    ):
        preview_msg = format_draft_summary(draft, draft_id, issue_num, preview_url, actions_url, include_cli_hints=True)
        try:
            await interaction.user.send(content=preview_msg)
            await interaction.edit_original_response(
                content="✅ Draft generated and pushed to staging! Links sent to your DMs."
            )
        except discord.Forbidden:
            await interaction.edit_original_response(
                content="❌ Draft generated and staged successfully, but I couldn't send you the preview link. **Please enable DMs from server members** and run the command again."
            )

    @app_commands.command(
        name="preview",
        description="Generate a draft for an issue, push to staging, and DM you the preview link.",
    )
    @app_commands.describe(issue_num="GitHub issue number on the Prod repository")
    @require_clearance("volunteer_technical")
    async def preview(self, interaction: discord.Interaction, issue_num: int):
        owner = config.PROD_REPO_OWNER
        repo = config.PROD_REPO_NAME
        self.bot.loop.create_task(self._background_preview(interaction, owner, repo, issue_num))

    async def _background_preview(self, interaction: discord.Interaction, owner: str, repo: str, issue_num: int):
        try:
            steps = ["Fetch Issue Context", "Run LLM & Download Media", "Push to Staging"]
            progress = ProgressIndicator(interaction, steps, f"PR Automation: #{issue_num}")
            draft, draft_id, preview_url, actions_url = await run_stage_issue_draft(
                owner, repo, issue_num, interaction.user.name, progress_cb=progress.update
            )
            await self._send_preview_dm(interaction, draft, draft_id, str(issue_num), preview_url, actions_url)
        except Exception as e:
            await report_error(interaction, e, "Error generating draft")

    @app_commands.command(
        name="set-images",
        description="Override AI image selection by manually specifying candidate IDs.",
    )
    @app_commands.describe(
        draft_id="The ID of the draft",
        candidate_ids="Comma-separated candidate IDs (e.g. img_1,img_2), or 'clear' to remove images",
    )
    @require_clearance("volunteer_technical")
    async def set_images(self, interaction: discord.Interaction, draft_id: str, candidate_ids: str):
        if not re.match(r"^[\w.-]+$", draft_id):
            return await interaction.response.send_message("❌ Invalid draft ID format.", ephemeral=True)

        c_ids = [c.strip() for c in candidate_ids.split(",") if c.strip()]
        if not c_ids:
            return await interaction.response.send_message("❌ Please provide at least one candidate ID.", ephemeral=True)

        await interaction.response.send_message(f"⚙️ Applying manual image override to `{draft_id}`...", ephemeral=True)
        self.bot.loop.create_task(self._background_set_images(interaction, draft_id, c_ids))

    async def _background_set_images(self, interaction: discord.Interaction, draft_id: str, candidate_ids: list[str]):
        try:
            draft, preview_url, actions_url = await run_override_draft_images(draft_id, candidate_ids)
            issue_num = draft.branch_name.split("-")[-1]
            await self._send_preview_dm(interaction, draft, draft_id, issue_num, preview_url, actions_url)
        except ValueError as ve:
            await interaction.edit_original_response(content=f"❌ {ve}")
        except Exception as e:
            await report_error(interaction, e, "Error applying image override")

    @app_commands.command(
        name="approve",
        description="Approve a staged draft. Opens a Pull Request to the Production repository.",
    )
    @app_commands.describe(draft_id="The ID of the draft to approve")
    @require_clearance("volunteer_technical")
    async def approve(self, interaction: discord.Interaction, draft_id: str):
        if not re.match(r"^[\w.-]+$", draft_id):
            return await interaction.response.send_message("❌ Invalid draft ID format.", ephemeral=True)
        await interaction.response.send_message(
            f"🚀 Promoting draft `{draft_id}`...\nOpening Cross-Repo PR to Production...", ephemeral=True
        )
        self.bot.loop.create_task(self._background_approve(interaction, draft_id))

    async def _background_approve(self, interaction: discord.Interaction, draft_id: str):
        try:
            _, status_msg = await run_publish_draft(draft_id)
            await interaction.edit_original_response(content=status_msg)
        except ValueError as ve:
            await interaction.edit_original_response(content=f"❌ {ve}")
        except Exception as e:
            await report_error(interaction, e, "Error submitting PR")

    @app_commands.command(name="status", description="List pending PR drafts currently active on Staging.")
    @require_clearance("volunteer_technical")
    async def status(self, interaction: discord.Interaction):
        try:
            drafts = [k for k in list_keys(subdir="pr_drafts") if k.endswith(".json")]
            if not drafts:
                return await interaction.response.send_message("No pending drafts found.", ephemeral=True)

            msg = "**Pending Staged Drafts:**\n"
            for d in drafts:
                try:
                    draft_path = cache_get(d, subdir="pr_drafts")
                    data = json.loads(draft_path.read_text(encoding="utf-8"))
                    msg += f"- ID: `{draft_path.stem}` | Target: `{data.get('target_path', 'unknown')}`\n"
                except Exception:
                    continue
            await interaction.response.send_message(msg, ephemeral=True)
        except Exception as e:
            await report_error(interaction, e, "Error retrieving status")


async def setup(bot: commands.Bot):
    await bot.add_cog(PRAutomationCog(bot))
