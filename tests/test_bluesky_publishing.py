import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import pytest

import config
from cogs.social_publishing import (
    MarkPostedModal,
    SocialReviewButton,
    build_review_embed,
    build_review_view,
    social_editions_store,
)
from models.onr import WeeklyTopPaperItem, WeeklyTopPapersExport, WeeklyWindow
from models.social import PlatformPublishState, WeeklyVideoEdition
from pipeline.video import renderer
from pipeline.video.caption import BLUESKY_POST_MAX_CHARS, build_bluesky_post, build_caption_for_platform
from pipeline.video.formats import FORMATS, get_format
from pipeline.video.slides_common import load_theme
from services import bluesky


class _FakeResp:
    def __init__(self, status: int, json_data=None, text_data: str = ""):
        self.status = status
        self._json = json_data if json_data is not None else {}
        self._text = text_data

    async def json(self):
        return self._json

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _sample_export() -> WeeklyTopPapersExport:
    items = [
        WeeklyTopPaperItem(
            rank=1, arxiv_id="2612.00010", title="NIR2FPGA: Streaming Accelerators for SNNs",
            authors=["Alice Smith", "Bob Jones"], authors_display="Alice Smith, Bob Jones",
            abstract="End-to-end spiking FPGA compiler.", url="https://arxiv.org/abs/2612.00010",
            published_date="2026-12-03T00:00:00Z", license="http://creativecommons.org/licenses/by/4.0/",
            license_display="CC BY", onr_tier="Gold", poster="auto", proposed_at="2026-12-04T21:00:00+00:00",
            status="active", message_id=101, flame_count=5, thread_messages=2, participant_count=2,
            engagement_display="🔥 5 Votes | 💬 2 Comments",
        ),
        WeeklyTopPaperItem(
            rank=2, arxiv_id="2612.00099", title="Restricted NC Paper",
            authors=["Carol"], authors_display="Carol", abstract="Abs",
            url="https://arxiv.org/abs/2612.00099", published_date="2026-12-03T00:00:00Z",
            license="http://creativecommons.org/licenses/by-nc/4.0/", license_display="CC BY-NC",
            onr_tier="Silver", poster="auto", proposed_at="2026-12-04T21:00:00+00:00",
            status="proposed", message_id=102, flame_count=9, thread_messages=0, participant_count=0,
            engagement_display="🔥 9 Votes | 💬 0 Comments",
        ),
    ]
    return WeeklyTopPapersExport(
        note="test", generated_at="2026-12-15T21:05:00+00:00",
        window=WeeklyWindow(days=7, min_age_days=7, start_utc="2026-12-01T21:30:00+00:00", end_utc="2026-12-08T21:30:00+00:00"),
        guild_id=999, channel_id=111, channel_name="research-feed", discussion_channel_name="research",
        discussion_duration_hours=168, total_candidates_in_window=2, limit=5, items=items,
    )


def test_bluesky_format_and_thread_captions_obey_300_char_limit():
    assert "bluesky" in FORMATS
    tpl = get_format("bluesky")
    assert (tpl.WIDTH, tpl.HEIGHT) == (1080, 1350)
    assert renderer.compute_total_duration([5.5] + [7.0] * 5 + [5.5], xfade_s=0.50) == pytest.approx(43.0)

    export = _sample_export()
    slides = tpl.build_slides(export.model_dump(), load_theme(), discord_url="https://discord.gg/Xr5jzTQSpC")
    assert [n for n, _, _ in slides] == ["00_intro", "01_paper", "99_cta"]
    assert "Link in thread" in slides[-1][1]

    caption = build_bluesky_post(export)
    assert build_caption_for_platform("bluesky", export) == caption
    posts = bluesky.parse_bluesky_thread(caption)
    assert len(posts) == 3  # root + 1 permissive paper + CTA
    assert all(len(p) <= BLUESKY_POST_MAX_CHARS for p in posts)
    assert "Restricted NC Paper" not in caption
    assert "https://arxiv.org/abs/2612.00010" in posts[1]
    assert "https://discord.gg/Xr5jzTQSpC" in posts[2]


def test_extract_facets_handles_utf8_emoji_offsets_urls_and_hashtags():
    text = "🔥 Read https://arxiv.org/abs/2612.00010! #OpenScience #SNN"
    facets = bluesky.extract_facets(text)
    assert len(facets) == 3

    raw = text.encode("utf-8")
    link_f = facets[0]
    assert link_f["features"][0]["$type"] == "app.bsky.richtext.facet#link"
    assert link_f["features"][0]["uri"] == "https://arxiv.org/abs/2612.00010"
    assert raw[link_f["index"]["byteStart"] : link_f["index"]["byteEnd"]] == b"https://arxiv.org/abs/2612.00010"

    tag1 = facets[1]
    assert tag1["features"][0]["tag"] == "OpenScience"
    assert raw[tag1["index"]["byteStart"] : tag1["index"]["byteEnd"]] == b"#OpenScience"


def test_publish_bluesky_video_thread_uses_real_pds_aud_polls_blob_and_chains_replies(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BLUESKY_HANDLE", "onm.bsky.social")
    monkeypatch.setattr(config, "BLUESKY_APP_PASSWORD", "abcd-efgh-ijkl-mnop")
    monkeypatch.setattr(config, "BLUESKY_SERVICE_URL", "https://bsky.social")
    assert bluesky.is_bluesky_configured() is True

    mp4 = tmp_path / "2026-12-15_bluesky.mp4"
    mp4.write_bytes(b"MP4VIDEO")

    post_calls, get_calls = [], []
    record_idx = 0
    poll_states = [
        _FakeResp(200, {"jobStatus": {"jobId": "job_1", "state": "JOB_STATE_PROCESSING"}}),
        _FakeResp(200, {"jobStatus": {"jobId": "job_1", "state": "JOB_STATE_COMPLETED", "blob": {"$type": "blob", "ref": {"$link": "bafk123"}}}}),
    ]

    def fake_post(url, json=None, data=None, params=None, headers=None):
        nonlocal record_idx
        post_calls.append((url, json, params, headers))
        if url.endswith("createSession"):
            return _FakeResp(
                200,
                {
                    "did": "did:plc:onm123",
                    "handle": "onm.bsky.social",
                    "accessJwt": "jwt_main",
                    "didDoc": {
                        "service": [
                            {"id": "#atproto_pds", "type": "AtprotoPersonalDataServer", "serviceEndpoint": "https://morel.us-east.host.bsky.network"}
                        ]
                    },
                },
            )
        if "app.bsky.video.uploadVideo" in url:
            return _FakeResp(409, {"error": "already_exists", "jobId": "job_1"})
        if url.endswith("createRecord"):
            record_idx += 1
            return _FakeResp(200, {"uri": f"at://did:plc:onm123/app.bsky.feed.post/rkey{record_idx}", "cid": f"cid{record_idx}"})
        raise AssertionError(f"Unexpected POST {url}")

    def fake_get(url, params=None, headers=None):
        get_calls.append((url, params, headers))
        if "getServiceAuth" in url:
            return _FakeResp(200, {"token": "svc_tok_999"})
        if "getJobStatus" in url:
            return poll_states.pop(0)
        raise AssertionError(f"Unexpected GET {url}")

    fake_session = MagicMock(post=fake_post, get=fake_get)
    with patch("services.bluesky.get_session", AsyncMock(return_value=fake_session)), \
         patch("services.bluesky.asyncio.sleep", AsyncMock()):
        root_uri, post_url, posted_n = asyncio.run(
            bluesky.publish_bluesky_video_thread(
                mp4_path=mp4,
                posts=["🔥 Root video post #OpenScience", "1/1 Paper https://arxiv.org/abs/2612.00010", "Join https://discord.gg/Xr5jzTQSpC"],
                alt_text="Weekly papers alt",
            )
        )

    assert root_uri == "at://did:plc:onm123/app.bsky.feed.post/rkey1"
    assert post_url == "https://bsky.app/profile/onm.bsky.social/post/rkey1"
    assert posted_n == 3

    # Verify service auth targeted the real PDS host from didDoc
    assert get_calls[0][0] == "https://morel.us-east.host.bsky.network/xrpc/com.atproto.server.getServiceAuth"
    assert get_calls[0][1]["aud"] == "did:web:morel.us-east.host.bsky.network"

    # Verify root post attached video embed & replies chained root/parent properly
    rec_posts = [c[1]["record"] for c in post_calls if c[0].endswith("createRecord")]
    assert rec_posts[0]["embed"]["$type"] == "app.bsky.embed.video"
    assert rec_posts[0]["embed"]["aspectRatio"] == {"width": 1080, "height": 1350}
    assert rec_posts[0]["embed"]["alt"] == "Weekly papers alt"
    assert rec_posts[1]["reply"]["root"]["uri"] == root_uri
    assert rec_posts[1]["reply"]["parent"]["uri"] == root_uri
    assert rec_posts[2]["reply"]["root"]["uri"] == root_uri
    assert rec_posts[2]["reply"]["parent"]["uri"] == "at://did:plc:onm123/app.bsky.feed.post/rkey2"


def test_discord_hitl_bluesky_approve_and_manual_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(config, "BLUESKY_HANDLE", None)
    monkeypatch.setattr(config, "BLUESKY_APP_PASSWORD", None)

    mp4 = tmp_path / "2026-12-15_bluesky.mp4"
    mp4.write_bytes(b"MP4")
    edition = WeeklyVideoEdition(
        edition_id="2026-12-15",
        created_at="2026-12-15T21:05:00+00:00",
        overall_status="pending_approval",
        top5_export_path=str(tmp_path / "missing.json"),
        featured_arxiv_ids=["2612.00010"],
        platforms={
            "bluesky": PlatformPublishState(
                status="pending_approval",
                rendered_mp4_path=str(mp4),
                caption_text="🔥 Root\n---\nReply 1",
                review_starter_message_id=601,
            )
        },
    )
    social_editions_store.put("2026-12-15", edition)

    def _make_inter():
        inter = MagicMock()
        member = MagicMock(spec=discord.Member)
        member.guild_permissions.administrator = True
        member.roles = []
        member.mention = "<@1>"
        inter.user = member
        inter.guild = MagicMock(spec=discord.Guild)
        inter.message = MagicMock(edit=AsyncMock())
        inter.response.defer = AsyncMock()
        inter.response.send_message = AsyncMock()
        inter.response.send_modal = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    async def _run():
        # Manual mode fallback when credentials are unset
        btn = SocialReviewButton("approve", "2026-12-15", "bluesky", "✅ Mark Posted", discord.ButtonStyle.success)
        i_manual = _make_inter()
        await btn.callback(i_manual)
        assert isinstance(i_manual.response.send_modal.await_args.args[0], MarkPostedModal)

        # API mode when handle + app password are set
        monkeypatch.setattr(config, "BLUESKY_HANDLE", "onm.bsky.social")
        monkeypatch.setattr(config, "BLUESKY_APP_PASSWORD", "app-pw")
        assert "Bluesky API (@onm.bsky.social)" in build_review_embed(edition, "bluesky").description
        assert build_review_view("2026-12-15", "bluesky").children[0].label == "✅ Approve & Publish"

        starter_msg = MagicMock(edit=AsyncMock())
        parent_chan = MagicMock(spec=discord.TextChannel)
        parent_chan.fetch_message = AsyncMock(return_value=starter_msg)

        i_api = _make_inter()
        with patch(
            "cogs.social_publishing.publish_bluesky_video_thread",
            AsyncMock(return_value=("at://did:plc:onm/app.bsky.feed.post/xyz", "https://bsky.app/profile/onm.bsky.social/post/xyz", 2)),
        ) as mock_pub, \
             patch("cogs.social_publishing.resolve_text_channel", return_value=parent_chan):
            await btn.callback(i_api)

        assert mock_pub.await_count == 1
        assert mock_pub.await_args.kwargs["posts"] == ["🔥 Root", "Reply 1"]
        assert i_api.followup.send.await_args.kwargs["ephemeral"] is False
        assert "https://bsky.app/profile/onm.bsky.social/post/xyz" in i_api.followup.send.await_args.args[0]
        assert "2/2" in i_api.followup.send.await_args.args[0]

    asyncio.run(_run())
    saved = social_editions_store.get("2026-12-15")
    assert saved.overall_status == "published"
    assert saved.platforms["bluesky"].external_post_url == "https://bsky.app/profile/onm.bsky.social/post/xyz"
