import asyncio
from unittest.mock import AsyncMock, patch
import aiohttp
import pytest
from models.github import GitHubComment, GitHubUser
from pipeline.pr_automation.fetch_images import SafeSSRFResolver, _extract_from_text, extract_image_candidates
from pipeline.pr_automation.fetch_issue import IssueContext


def test_extract_markdown_syntax():
    text = "Here is an image: ![Alt text](https://example.com/logo.png)"
    candidates, _ = _extract_from_text(text, "issue_body", 1)

    assert len(candidates) == 1
    assert candidates[0].url == "https://example.com/logo.png"
    assert candidates[0].alt_text == "Alt text"
    assert "Here is an image:" in candidates[0].surrounding_text


def test_extract_html_img_tag():
    text = '<img src="https://example.com/logo.jpg" alt="test" width="200">'
    candidates, _ = _extract_from_text(text, "issue_body", 1)

    assert len(candidates) == 1
    assert candidates[0].url == "https://example.com/logo.jpg"
    assert candidates[0].alt_text == "test"


def test_extract_bare_url():
    text = "Check this out https://example.com/logo.webp?size=large"
    candidates, _ = _extract_from_text(text, "issue_body", 1)

    assert len(candidates) == 1
    assert candidates[0].url == "https://example.com/logo.webp?size=large"
    assert "Check this out" in candidates[0].surrounding_text


def test_deduplication():
    text = """
    ![alt](https://example.com/logo.png)
    <img src="https://example.com/logo.png">
    https://example.com/logo.png
    """
    candidates, _ = _extract_from_text(text, "issue_body", 1)
    assert len(candidates) == 1


def test_extract_image_candidates_from_issue_and_comments():
    issue = IssueContext(
        owner="open-neuromorphic",
        repo="open-neuromorphic.github.io",
        number=1,
        title="Test",
        body="Logo: ![logo](https://example.com/a.png)",
        author="alice",
        labels=[],
        comments=[GitHubComment(body="Dark logo: https://example.com/b.png", user=GitHubUser(login="bob"))]
    )
    candidates = extract_image_candidates(issue)
    assert [c.candidate_id for c in candidates] == ["img_1", "img_2"]
    assert [c.source_location for c in candidates] == ["issue_body", "comment_1"]


def test_safe_ssrf_resolver_allows_public_and_blocks_internal():
    async def _run():
        resolver = SafeSSRFResolver()

        public_entry = [{"host": "140.82.121.4", "port": 443, "family": 2, "proto": 6, "flags": 0}]
        mixed_entries = [
            {"host": "10.0.0.5", "port": 443, "family": 2, "proto": 6, "flags": 0},
            {"host": "93.184.216.34", "port": 443, "family": 2, "proto": 6, "flags": 0},
        ]

        with patch.object(aiohttp.DefaultResolver, "resolve", AsyncMock(return_value=public_entry)):
            resolved = await resolver.resolve("github.com", 443, 2)
            assert len(resolved) == 1
            assert resolved[0]["host"] == "140.82.121.4"

        with patch.object(aiohttp.DefaultResolver, "resolve", AsyncMock(return_value=mixed_entries)):
            resolved = await resolver.resolve("example.com", 443, 2)
            assert [h["host"] for h in resolved] == ["93.184.216.34"]

        for blocked_ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1"):
            blocked_entry = [{"host": blocked_ip, "port": 80, "family": 2, "proto": 6, "flags": 0}]
            with patch.object(aiohttp.DefaultResolver, "resolve", AsyncMock(return_value=blocked_entry)):
                with pytest.raises(OSError, match="SSRF Attempt detected"):
                    await resolver.resolve("internal.local", 80, 2)

    asyncio.run(_run())