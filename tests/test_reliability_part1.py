import asyncio
import json
from unittest.mock import AsyncMock, MagicMock
import discord
import pytest
from pydantic import BaseModel, ValidationError

import config
from cogs.onm_indent import IdentityValidationCog
from models.meta import (
    MetaLoadError,
    ThreadEntry,
    VerificationStatus,
    append_review_proposals,
    apply_review_decision,
    load_entity_glossary,
    load_review_queue,
    load_threads_ledger,
    save_threads_ledger,
)
from pipeline.summarize.monthly_digest import ProposedLedgerUpdate
from services.state_store import TypedStateStore


class _DummyState(BaseModel):
    value: str


def test_thread_entry_and_proposed_update_enforce_status_enum():
    with pytest.raises(ValidationError):
        ProposedLedgerUpdate(thread_id="onr-launch", status="completed", date="2026-12-19", history_note="Done")

    entry = ThreadEntry(title="ONR", status="active", last_updated="2026-12-01", last_updated_by_run="seed")
    with pytest.raises(ValidationError):
        entry.status = "bogus_status"


def test_threads_ledger_accepts_custom_category_and_preserves_extra_fields(tmp_path):
    ledger_path = tmp_path / "threads_ledger.json"
    ledger_path.write_text(
        json.dumps({
            "funding": {
                "title": "Funding Strategy",
                "category": "financial-sustainability",
                "status": "in_progress",
                "owner": "ec",
                "last_updated": "2026-12-01",
                "last_updated_by_run": "bootstrap",
            }
        }),
        encoding="utf-8",
    )
    loaded = load_threads_ledger(ledger_path, strict=True)
    assert loaded["funding"].category == "financial-sustainability"
    assert loaded["funding"].status == "active"

    save_threads_ledger(ledger_path, loaded)
    raw_saved = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert raw_saved["funding"]["category"] == "financial-sustainability"
    assert raw_saved["funding"]["owner"] == "ec"


def test_apply_review_decision_refuses_corrupt_ledger_and_normalizes_aliases(tmp_path):
    meta_dir = tmp_path / "meta"
    meta_dir.mkdir()
    ledger_path = meta_dir / "threads_ledger.json"
    queue_path = meta_dir / "pending_review.json"

    ledger_path.write_text("{corrupt json", encoding="utf-8")
    append_review_proposals(
        queue_path,
        [{"thread_id": "t1", "status": "completed", "date": "2026-12-19", "history_note": "Shipped", "source_run": "digest:ec:2026-12"}],
    )
    with pytest.raises(MetaLoadError):
        apply_review_decision(meta_dir, "accept")
    assert ledger_path.read_text(encoding="utf-8") == "{corrupt json"
    assert len(load_review_queue(queue_path, strict=True)) == 1

    ledger_path.write_text(
        json.dumps({"t1": {"title": "Thread 1", "status": "active", "last_updated": "2026-12-01", "last_updated_by_run": "seed"}}),
        encoding="utf-8",
    )
    ok, msg = apply_review_decision(meta_dir, "accept")
    assert ok is True and "Accepted `t1`" in msg
    assert load_threads_ledger(ledger_path, strict=True)["t1"].status == "resolved"
    assert not queue_path.exists()

    append_review_proposals(
        queue_path,
        [{"thread_id": "t1", "status": "totally_invalid", "date": "2026-12-20", "history_note": "Bad", "source_run": "digest:ec:2026-12"}],
    )
    with pytest.raises(ValueError, match="Invalid thread status"):
        apply_review_decision(meta_dir, "accept")
    assert len(load_review_queue(queue_path, strict=True)) == 1
    assert load_threads_ledger(ledger_path, strict=True)["t1"].status == "resolved"


def test_append_review_proposals_deduplicates_reruns(tmp_path):
    queue_path = tmp_path / "pending_review.json"
    p1 = {"thread_id": "t1", "status": "active", "date": "2026-12-10", "history_note": "Note A", "source_run": "digest:ec:2026-12"}
    p1_dup = {"thread_id": "t1", "status": "active", "date": "2026-12-10", "history_note": "Note A rephrased", "source_run": "digest:ec:2026-12"}
    p2 = {"thread_id": "t1", "status": "active", "date": "2026-12-15", "history_note": "Note B", "source_run": "digest:ec:2026-12"}

    assert append_review_proposals(queue_path, [p1, p2]) == 2
    assert append_review_proposals(queue_path, [p1_dup, p2]) == 0
    assert len(load_review_queue(queue_path, strict=True)) == 2


def test_typed_state_store_put_writes_atomically(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path / "state"))
    store = TypedStateStore(_DummyState, "atomic_test")
    store.put("item1", _DummyState(value="v1"))
    store.put("item1", _DummyState(value="v2"))
    assert store.get("item1").value == "v2"
    assert list((tmp_path / "state" / "atomic_test").glob("*.tmp")) == []


def test_ident_link_preserves_verified_status_validates_url_and_blocks_corrupt_overwrite(tmp_path, monkeypatch):
    meta_dir = tmp_path / "meta"
    meta_dir.mkdir()
    monkeypatch.setattr(config, "META_DIR", str(meta_dir))
    glossary_path = meta_dir / "entity_glossary.json"
    cog = IdentityValidationCog(MagicMock())

    def _interaction(username: str = "alice", uid: int = 10):
        inter = MagicMock()
        inter.user = MagicMock(id=uid, mention=f"<@{uid}>")
        inter.user.name = username
        inter.guild = None
        inter.response.send_message = AsyncMock()
        return inter

    bad_inter = _interaction()
    asyncio.run(cog.ident_link.callback(cog, bad_inter, "GitHub", "javascript:alert(1)"))
    assert "valid public" in bad_inter.response.send_message.await_args.args[0].lower()

    glossary_path.write_text("{broken_json", encoding="utf-8")
    corrupt_inter = _interaction()
    asyncio.run(cog.ident_link.callback(cog, corrupt_inter, "GitHub", "https://github.com/alice"))
    assert glossary_path.read_text(encoding="utf-8") == "{broken_json"
    assert "could not be read safely" in corrupt_inter.response.send_message.await_args.args[0].lower()

    glossary_path.write_text(
        json.dumps({
            "alice": {
                "canonical_name": "Alice Smith",
                "discord_handles": ["alice"],
                "verification_status": "verified",
                "social_links": {"GitHub": "https://github.com/alice"},
            }
        }),
        encoding="utf-8",
    )
    ok_inter = _interaction()
    asyncio.run(cog.ident_link.callback(cog, ok_inter, "LinkedIn", "https://linkedin.com/in/alice"))
    loaded = load_entity_glossary(glossary_path, strict=True)
    assert loaded["alice"].verification_status == VerificationStatus.VERIFIED
    assert loaded["alice"].social_links == {"GitHub": "https://github.com/alice"}
    assert loaded["alice"].pending_social_links == {"LinkedIn": "https://linkedin.com/in/alice"}

    spam_inter = _interaction()
    asyncio.run(cog.ident_link.callback(cog, spam_inter, "X", "https://x.com/alice"))
    assert "please wait" in spam_inter.response.send_message.await_args.args[0].lower()

    admin_inter = MagicMock()
    admin_inter.response.send_message = AsyncMock()
    member = MagicMock(spec=discord.Member, mention="<@10>")
    member.name = "alice"
    asyncio.run(cog.ident_verify.callback(cog, admin_inter, member))
    after = load_entity_glossary(glossary_path, strict=True)
    assert after["alice"].verification_status == VerificationStatus.VERIFIED
    assert after["alice"].social_links == {
        "GitHub": "https://github.com/alice",
        "LinkedIn": "https://linkedin.com/in/alice",
    }
    assert after["alice"].pending_social_links == {}
    assert after["alice"].verification_token is None
