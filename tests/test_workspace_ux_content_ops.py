import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import pytest

import config
from cogs.menu_content_ops import (
    CachedIssueList,
    ContentOpsMenuCog,
    handle_export_issues,
    handle_generate_draft,
    handle_guide_back,
    handle_guide_show,
    handle_img_apply,
    handle_img_toggle,
    handle_main_screen,
    handle_nav_drafts,
    handle_nav_images,
)
from models.github import GitHubComment, GitHubIssue, GitHubUser
from pipeline.pr_automation.fetch_images import ImageCandidate
from pipeline.pr_automation.generate_content import ContentDraft
from utils.menu_framework import MenuSession


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "PROD_REPO_OWNER", "open-neuromorphic")
    monkeypatch.setattr(config, "PROD_REPO_NAME", "open-neuromorphic.github.io")
    monkeypatch.setattr(config, "STAGING_REPO_OWNER", "bot-onm")
    monkeypatch.setattr(config, "STAGING_REPO_NAME", "open-neuromorphic.github.io")
    yield tmp_path


def _component_interaction():
    interaction = MagicMock()
    interaction.type = discord.InteractionType.component
    interaction.user = MagicMock(id=1, send=AsyncMock())
    interaction.user.name = "alice"
    interaction.client = MagicMock()
    state = {"idx": 0}

    def _is_done():
        return state["idx"] > 0

    async def _edit_msg(**kwargs):
        state["idx"] += 1

    interaction.response.is_done.side_effect = _is_done
    interaction.response.edit_message = AsyncMock(side_effect=_edit_msg)
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction


def test_content_ops_main_flattened_and_guide_roundtrip(isolated_env):
    async def _run():
        bot = MagicMock()
        bot.menu_registry = {}
        cog = ContentOpsMenuCog(bot)
        assert "generate_draft" in cog.bot.menu_registry
        assert "img_apply" in cog.bot.menu_registry
        assert "guide_show" in cog.bot.menu_registry

        session = MenuSession(session_id="cops01", bot_id="onm-content-ops", owner_id=1)
        inter = _component_interaction()
        await handle_main_screen(inter, session)
        labels = [c.label for c in inter.response.edit_message.await_args.kwargs["view"].children]
        assert "🌐 Website Issues" in labels
        assert "📢 Comms Issues" in labels

        inter_g = _component_interaction()
        await handle_guide_show(inter_g, session)
        assert session.current_screen == "GUIDE"
        assert session.previous_screen == "MAIN"

        inter_b = _component_interaction()
        await handle_guide_back(inter_b, session)
        assert session.current_screen == "MAIN"

    asyncio.run(_run())


def test_content_ops_export_issues_attaches_inline_without_dm(isolated_env):
    session = MenuSession(
        session_id="cops02",
        bot_id="onm-content-ops",
        owner_id=1,
        data_context={"current_repo": "communications"},
    )
    inter = _component_interaction()

    issues = [
        GitHubIssue(
            number=10,
            title="Update docs",
            state="open",
            body="Body text",
            user=GitHubUser(login="alice"),
            html_url="https://github.com/open-neuromorphic/communications/issues/10",
            comments=1,
        )
    ]
    comments = [GitHubComment(body="Looks good", user=GitHubUser(login="bob"))]

    with patch("cogs.menu_content_ops.search_issues", AsyncMock(return_value=issues)), \
         patch("cogs.menu_content_ops.get_issue_comments", AsyncMock(return_value=comments)):
        asyncio.run(handle_export_issues(inter, session))

    inter.response.send_message.assert_not_called()
    inter.followup.send.assert_not_called()
    inter.user.send.assert_not_called()
    final_kwargs = inter.edit_original_response.await_args.kwargs
    assert len(final_kwargs["attachments"]) == 1
    assert final_kwargs["attachments"][0].filename == "communications_issues.md"
    assert "Exported `1` open issue(s)" in final_kwargs["content"]


def test_content_ops_generate_draft_and_image_override_stay_in_workspace(isolated_env):
    issues_cache = CachedIssueList(issues=[
        GitHubIssue(
            number=504,
            title="New Tool",
            state="open",
            body="desc",
            user=GitHubUser(login="alice"),
            html_url="https://github.com/open-neuromorphic/open-neuromorphic.github.io/issues/504",
        )
    ])
    menu_dir = Path(config.CACHE_DIR) / "menu_data"
    menu_dir.mkdir(parents=True, exist_ok=True)
    (menu_dir / "issues_open-neuromorphic.github.io.json").write_text(issues_cache.model_dump_json(), encoding="utf-8")

    draft_id = "open-neuromorphic-open-neuromorphic.github.io-504_20261214123456"
    draft = ContentDraft(
        issue_ref="open-neuromorphic-open-neuromorphic.github.io-504",
        target_path="content/neuromorphic-computing/software/tool/index.md",
        content="---\ntitle: Tool\ntype: neuromorphic-software\ncategory: snn-framework\n---\nBody",
        branch_name="bot/issue-504",
        pr_title="Add Tool",
        pr_body="Fixes #504",
        generated_at="20261214123456",
        model_used="mock",
        discovered_candidates=[
            ImageCandidate(candidate_id="img_1", url="https://example.com/a.png", source_location="issue_body"),
            ImageCandidate(candidate_id="img_2", url="https://example.com/b.png", source_location="issue_body"),
        ],
    )
    pr_dir = Path(config.CACHE_DIR) / "pr_drafts"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / f"{draft_id}.json").write_text(draft.model_dump_json(indent=2), encoding="utf-8")
    (pr_dir / f"{draft_id}.md").write_text(draft.content, encoding="utf-8")

    session = MenuSession(
        session_id="cops03",
        bot_id="onm-content-ops",
        owner_id=1,
        data_context={"current_repo": "open-neuromorphic.github.io"},
    )
    inter = _component_interaction()

    with patch(
        "cogs.menu_content_ops.run_stage_issue_draft",
        AsyncMock(return_value=(draft, draft_id, "https://bot-onm.github.io/preview/", "https://github.com/actions")),
    ):
        asyncio.run(handle_generate_draft(inter, session, "504"))

    inter.response.send_message.assert_not_called()
    inter.followup.send.assert_not_called()
    inter.user.send.assert_not_called()
    final_kwargs = inter.edit_original_response.await_args.kwargs
    assert "STAGED" in final_kwargs["content"]
    assert len(final_kwargs["attachments"]) == 1
    assert final_kwargs["attachments"][0].filename == "issue_504_draft.md"

    # Toggle candidate images and apply override inside the workspace
    inter_img = _component_interaction()
    asyncio.run(handle_nav_images(inter_img, session, "504"))
    assert session.current_screen == "IMAGE_OVERRIDE"

    inter_tog = _component_interaction()
    asyncio.run(handle_img_toggle(inter_tog, session, "504:img_2"))
    assert session.data_context["img_sel"] == ["img_2"]

    inter_apply = _component_interaction()
    with patch(
        "cogs.menu_content_ops.run_override_draft_images",
        AsyncMock(return_value=(draft, "https://bot-onm.github.io/preview/", "https://github.com/actions")),
    ) as mock_ov:
        asyncio.run(handle_img_apply(inter_apply, session, "504"))

    mock_ov.assert_awaited_once()
    assert session.current_screen == "ISSUE_DETAIL"
    assert "Updated images (img_2)" in inter_apply.edit_original_response.await_args.kwargs["content"]

    inter_drafts = _component_interaction()
    asyncio.run(handle_nav_drafts(inter_drafts, session))
    assert session.current_screen == "STAGED_DRAFTS"
    assert "#504: Add Tool" in inter_drafts.response.edit_message.await_args.kwargs["content"]
