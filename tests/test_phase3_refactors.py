import asyncio
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import pytest

import config
from cogs.menu_scribe import handle_ff_set_tier
from cogs.social_digest import SocialDigestCog
from context_engine.library_index import ContextLibrary
from models.onr import ArxivPaper, ONRState
from pipeline.summarize.guide import build_guide_context
from pipeline.summarize.monthly_digest import run_monthly_digest
from services.entity_lookup import get_unmapped_entities, resolve_discord_author
from services.state_store import SQLiteStateStore
from utils.menu_framework import MenuSession


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "LIBRARY_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config, "SOURCES_DIR", str(tmp_path / "sources"))
    monkeypatch.setattr(config, "EC_MEETINGS_DIR", str(tmp_path / "sources" / "ec_meetings"))
    monkeypatch.setattr(config, "FATHOM_RAW_DIR", str(tmp_path / "sources" / "fathom" / "raw"))
    monkeypatch.setattr(config, "FATHOM_FMT_DIR", str(tmp_path / "sources" / "fathom" / "formatted"))
    monkeypatch.setattr(config, "FIREFLIES_DIR", str(tmp_path / "sources" / "fireflies"))
    monkeypatch.setattr(config, "FIREFLIES_RAW_DIR", str(tmp_path / "sources" / "fireflies" / "raw"))
    monkeypatch.setattr(config, "FIREFLIES_FMT_DIR", str(tmp_path / "sources" / "fireflies" / "formatted"))
    monkeypatch.setattr(config, "FIREFLIES_BLANKS_DIR", str(tmp_path / "sources" / "fireflies" / "blanks"))
    monkeypatch.setattr(config, "ONR_TRANSCRIPTS_DIR", str(tmp_path / "sources" / "onr_transcripts"))
    monkeypatch.setattr(config, "DRAFTS_RESEARCH_TRANSCRIPTS_DIR", str(tmp_path / "drafts" / "research" / "transcripts"))
    monkeypatch.setattr(config, "DISCORD_LOGS_DIR", str(tmp_path / "sources" / "discord"))
    monkeypatch.setattr(config, "ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(config, "DIGESTS_DIR", str(tmp_path / "artifacts" / "digests"))
    monkeypatch.setattr(config, "SUMMARIES_DIR", str(tmp_path / "artifacts" / "summaries"))
    monkeypatch.setattr(config, "META_DIR", str(tmp_path / "meta"))
    monkeypatch.setattr(config, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))

    ContextLibrary._instance = None
    yield tmp_path
    ContextLibrary._instance = None


def test_sqlite_state_store_auto_imports_and_indexes(isolated_env):
    papers_legacy = Path(config.STATE_DIR) / "researchbot" / "onr_papers"
    stats_legacy = Path(config.STATE_DIR) / "researchbot" / "onr_stats"
    papers_legacy.mkdir(parents=True)
    stats_legacy.mkdir(parents=True)

    paper = ArxivPaper(
        arxiv_id="2612.00001",
        title="Neuromorphic Test",
        summary="Summary",
        authors=["Alice"],
        published_date="2026-12-01T00:00:00Z",
        url="https://arxiv.org/abs/2612.00001",
        license="http://creativecommons.org/licenses/by/4.0/",
        is_open_license=True,
    )
    (papers_legacy / "2612.00001.json").write_text(paper.model_dump_json(), encoding="utf-8")
    (papers_legacy / "latest_paper.json").write_text(paper.model_dump_json(), encoding="utf-8")

    s_prop = ONRState(arxiv_id="2612.00001", status="proposed", message_id=111, proposed_at="2026-12-01T00:00:00+00:00")
    s_exp = ONRState(arxiv_id="2612.00002", status="expired", message_id=222, proposed_at="2026-11-01T00:00:00+00:00")
    (stats_legacy / "2612.00001.json").write_text(s_prop.model_dump_json(), encoding="utf-8")
    (stats_legacy / "2612.00002.json").write_text(s_exp.model_dump_json(), encoding="utf-8")

    papers_store = SQLiteStateStore(ArxivPaper, "researchbot/onr.db", "onr_papers", legacy_subdir="researchbot/onr_papers")
    stats_store = SQLiteStateStore(ONRState, "researchbot/onr.db", "onr_stats", legacy_subdir="researchbot/onr_stats")

    assert asyncio.run(papers_store.count_async()) == 1
    assert asyncio.run(stats_store.count_async()) == 2
    assert asyncio.run(stats_store.get_by_message_id_async(111)).arxiv_id == "2612.00001"
    active = asyncio.run(stats_store.list_by_status_async(["proposed", "active"]))
    assert [s.arxiv_id for s in active] == ["2612.00001"]

    s_prop.status = "active"
    asyncio.run(stats_store.put_async("2612.00001", s_prop))
    assert asyncio.run(stats_store.get_async("2612.00001")).status == "active"


def test_migrate_onr_sqlite_script_dry_run_and_apply(tmp_path):
    base = tmp_path / "onm-library"
    papers_dir = base / "state" / "researchbot" / "onr_papers"
    stats_dir = base / "state" / "researchbot" / "onr_stats"
    papers_dir.mkdir(parents=True)
    stats_dir.mkdir(parents=True)

    paper_payload = {
        "arxiv_id": "2612.00010",
        "title": "Test",
        "summary": "S",
        "authors": ["A"],
        "published_date": "2026-12-01T00:00:00Z",
        "url": "https://arxiv.org/abs/2612.00010",
        "license": "cc",
        "is_open_license": True,
    }
    (papers_dir / "2612.00010.json").write_text(json.dumps(paper_payload), encoding="utf-8")
    (papers_dir / "latest_paper.json").write_text(json.dumps(paper_payload), encoding="utf-8")
    (stats_dir / "2612.00010.json").write_text(
        json.dumps({"arxiv_id": "2612.00010", "status": "proposed", "message_id": 9001, "proposed_at": "2026-12-01T00:00:00Z"}),
        encoding="utf-8",
    )

    script = Path("ops/migrate_onr_sqlite.py")
    subprocess.run([sys.executable, str(script), "--library-dir", str(base)], check=True)
    assert not (base / "state" / "researchbot" / "onr.db").exists()

    subprocess.run([sys.executable, str(script), "--library-dir", str(base), "--apply"], check=True)
    assert (base / "state" / "researchbot" / "onr.db").exists()
    assert (base / "cache" / "researchbot" / "latest_paper.json").exists()
    assert not papers_dir.exists()
    assert not stats_dir.exists()
    assert (base / "archive" / "onr_legacy_json" / "onr_papers" / "2612.00010.json").exists()


def test_guide_includes_ec_transcripts_and_monthly_digest_preserves_tier(isolated_env, monkeypatch):
    meta_dir = Path(config.META_DIR)
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "entity_glossary.json").write_text(json.dumps({"alice": {"canonical_name": "Alice"}}), encoding="utf-8")
    (meta_dir / "threads_ledger.json").write_text(
        json.dumps({
            "onr-launch": {
                "title": "ONR Launch",
                "status": "active",
                "last_updated": "2026-11-01",
                "last_updated_by_run": "seed",
            }
        }),
        encoding="utf-8",
    )

    ec_file = Path(config.FIREFLIES_FMT_DIR) / "2026-11-28_EC.txt"
    ec_file.parent.mkdir(parents=True, exist_ok=True)
    ec_file.write_text("EC_STRATEGIC_DECISION_DETAILS", encoding="utf-8")

    vol_log = Path(config.DISCORD_LOGS_DIR) / "tech-contributors" / "2026-11.txt"
    vol_log.parent.mkdir(parents=True, exist_ok=True)
    vol_log.write_text("[2026-11-10 10:00] Alice: Shipped feature X", encoding="utf-8")

    monkeypatch.setattr(config, "DISCORD_CHANNELS", [
        config.DiscordChannelSource(key="tech-contributors", channel_id=1, channel_name="tech", category_tag="tech-contributors", audience_tier="volunteer")
    ])

    lib = ContextLibrary()
    lib.add_or_update("fireflies:ec1", title="EC", date="2026-11-28", source_type="ec_transcript", category_tag="ec-meeting", source_path=str(ec_file), audience_tier="ec")

    guide_prompts = []

    async def fake_guide_route(req):
        guide_prompts.append(req.prompt)
        return MagicMock(content='{"guide_context": "- Active EC guide"}', model_used="mock")

    with patch("pipeline.summarize.guide.route_with_retry", side_effect=fake_guide_route):
        guide_path = asyncio.run(build_guide_context(lib))

    assert guide_path.exists()
    assert "EC_STRATEGIC_DECISION_DETAILS" in guide_prompts[0]

    digest_sys_prompts = []

    async def fake_digest_route(req):
        digest_sys_prompts.append(req.system)
        return MagicMock(content='{"markdown_digest": "Summary", "proposed_ledger_updates": []}', model_used="mock")

    with patch("pipeline.summarize.monthly_digest.route_with_retry", side_effect=fake_digest_route):
        d_path, delta_count = asyncio.run(run_monthly_digest("discord:tech-contributors", "2026-11", lib))

    assert d_path is not None and d_path.exists()
    assert delta_count == 0
    assert "onr-launch" in digest_sys_prompts[0]
    assert lib.get("digest:discord:tech-contributors:2026-11").audience_tier == "volunteer"


def test_fireflies_reclassification_and_unmapped_entity_tracking(isolated_env):
    ff_raw = Path(config.FIREFLIES_RAW_DIR)
    ff_fmt = Path(config.FIREFLIES_FMT_DIR)
    ff_raw.mkdir(parents=True, exist_ok=True)
    ff_fmt.mkdir(parents=True, exist_ok=True)

    (ff_raw / "rec999.json").write_text(
        json.dumps({
            "id": "rec999",
            "title": "Adhoc Research Sync",
            "dateString": "2026-12-01T10:00:00Z",
            "sentences": [{"text": "Discussing neuromorphic research infrastructure milestones."}],
        }),
        encoding="utf-8",
    )
    fmt_p = ff_fmt / "2026-12-01_Adhoc_rec999.txt"
    fmt_p.write_text("Transcript body", encoding="utf-8")

    lib = ContextLibrary()
    lib.add_or_update(
        "fireflies:rec999",
        title="Adhoc Research Sync",
        date="2026-12-01",
        source_type="meeting_transcript",
        category_tag="uncategorized",
        tagged_by="fireflies:auto_default_ec",
        external_id="rec999",
        source_path=str(fmt_p),
        audience_tier="ec",
    )

    session = MenuSession(
        session_id="abc12345",
        bot_id="onm-scribe",
        owner_id=1,
        data_context={"ff_classify_id": "fireflies:rec999", "ff_classify_rec_id": "rec999"},
    )
    interaction = MagicMock()
    interaction.response.is_done.return_value = True
    interaction.edit_original_response = AsyncMock()

    with patch("cogs.menu_scribe.update_menu_message", AsyncMock()):
        asyncio.run(handle_ff_set_tier(interaction, session, "onr_dev"))

    overrides = json.loads((Path(config.META_DIR) / "fireflies_overrides.json").read_text(encoding="utf-8"))
    assert overrides["rec999"]["audience_tier"] == "onr_dev"
    assert ContextLibrary().get("fireflies:rec999").audience_tier == "onr_dev"

    Path(config.META_DIR).mkdir(parents=True, exist_ok=True)
    (Path(config.META_DIR) / "entity_glossary.json").write_text("{}", encoding="utf-8")
    assert resolve_discord_author("new_contributor_handle") == "[UNMAPPED: new_contributor_handle]"
    assert "new_contributor_handle" in get_unmapped_entities()


def test_social_digest_defers_reply_context_to_top_users():
    now = datetime.now(timezone.utc)

    def _msg(uid: int, content: str, is_reply: bool = True):
        m = MagicMock()
        m.author.bot = False
        m.author.id = uid
        m.clean_content = content
        m.created_at = now
        m.reference = MagicMock(message_id=999, channel_id=1) if is_reply else None
        return m

    messages = [
        _msg(1, "Top user message one with good length"),
        _msg(1, "Top user message two with good length"),
        _msg(2, "Low user msg"),
    ]

    async def fake_history(**kwargs):
        for m in messages:
            yield m

    chan = MagicMock(spec=discord.TextChannel)
    chan.name = "general"
    chan.permissions_for.return_value = MagicMock(read_message_history=True)
    chan.history = fake_history

    guild = MagicMock(spec=discord.Guild)
    guild.name = "ONM"
    guild.me = MagicMock()
    guild.text_channels = [chan]
    guild.get_member.side_effect = lambda uid: MagicMock(display_name=f"User{uid}")

    interaction = MagicMock()
    interaction.guild = guild
    interaction.response.send_message = AsyncMock()

    cog = SocialDigestCog(MagicMock())
    cog._fetch_reply_context = AsyncMock(return_value="Parent: \"hi\"")

    with patch("cogs.social_digest.send_report", AsyncMock()):
        asyncio.run(cog.generate_activity_digest.callback(
            cog, interaction, num_users=1, days_lookback=7, include_reply_context=True
        ))

    assert cog._fetch_reply_context.await_count == 2
