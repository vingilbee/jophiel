"""Facts learned while she read a file are linked to her reads of it (services/attachment_memory.py), and a
deleted file leaves the fact readable with that evidence said to be gone. Real PostgreSQL (``TEST_DATABASE_URL``);
the extraction is scripted."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.ai.recall.contracts import MemoryRef, RecallRequest
from app.db.models import MemoryEvidence
from app.services import chat as chat_service
from app.services import asset_store, attachment_memory, observation, pages, recall
from tests.db_support import database, fact_line  # noqa: F401  (fixture)
from tests.desktop_support import isolated_redis  # noqa: F401  (autouse fixture)
from tests.test_desktop_sessions import _user, alice, db  # noqa: F401  (fixtures)

NOW = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    settings = SimpleNamespace(asset_store_dir=str(tmp_path / "assets"), asset_max_upload_mb=5)
    monkeypatch.setattr(asset_store, "get_settings", lambda: settings)
    return settings


def _read_file(db, user, conversation, message, asset_id, *, pages="120-128", mode="pages", query=None):
    """Her read of a file while answering ``message``, as read_attachment records it."""
    observation.record(db, observation.Report(
        user_id=user.id, source="conversation", source_instance=str(conversation.id),
        source_event_key=f"file_read:{uuid.uuid4().hex}", kind="file_read",
        payload={"asset_id": asset_id, "filename": "lease.pdf", "mode": mode, "pages": pages, "query": query,
                 "status": "read", "unit": "page", "total": 412},
        occurred_at=NOW, message_id=message.id))
    db.commit()


def _conversation(db, user):
    return chat_service.get_or_create_conversation(db, user_id=user.id, conversation_id=None)


def _said(db, conversation, words, answer):
    turn = uuid.uuid4()
    asked = chat_service.add_message(db, conversation=conversation, role="user", content=words, turn_id=turn)
    chat_service.add_message(db, conversation=conversation, role="assistant", content=answer, turn_id=turn)
    db.commit()
    return asked


def _learned(db, user, asked):
    """What the look back keeps of it: the line, and the files she read answering that message."""
    line = fact_line(user_id=user.id, kind="fact", normalized_key="home:lease_end", importance=0.7,
                     content="The user's lease ends in March.", source_message_id=asked.id)
    db.add(line)
    db.flush()
    pages._evidence(db, line, line.sources, "origin")
    attachment_memory.link_reads(db, user.id, asked.id, [line.id])
    db.commit()
    return line


def _shown(db, user, fact):
    result = recall.read(db, user.id, MemoryRef("line", str(fact.id)), include_evidence=True)
    return result, recall.render(result, now=NOW, zone="Europe/Lisbon")


def test_a_fact_learned_while_she_read_a_file_names_the_file_and_pages(db, alice, monkeypatch):
    conversation = _conversation(db, alice)
    asset_id = asset_store.save_bytes(alice.id, b"lease text", filename="lease.txt").asset_id
    asked = _said(db, conversation, "when does my lease end? it's attached", "Page 121 says it ends in March.")
    _read_file(db, alice, conversation, asked, asset_id)
    _read_file(db, alice, conversation, asked, asset_id, pages="121", mode="find", query="end date")
    fact = _learned(db, alice, asked)

    result, text = _shown(db, alice, fact)
    (record,) = result.records
    assert record.read_from == (f'"lease.pdf", pages 120-128 [file {asset_id}]',
                                f'"lease.pdf", searching for "end date" (page 121) [file {asset_id}]')
    assert [e.role for e in record.evidence] == ["origin", "basis", "basis"]
    assert "learned while you read \"lease.pdf\", pages 120-128" in text
    # The same job's links again (a retried job) add nothing.
    assert attachment_memory.link_reads(db, alice.id, asked.id, [fact.id]) == 2
    db.commit()
    assert db.scalar(select(func.count()).select_from(MemoryEvidence).where(
        MemoryEvidence.line_id == fact.id, MemoryEvidence.role == "basis")) == 2


def test_a_deleted_file_leaves_the_fact_readable_with_its_evidence_said_gone(db, alice, monkeypatch):
    conversation = _conversation(db, alice)
    asset_id = asset_store.save_bytes(alice.id, b"lease text", filename="lease.txt").asset_id
    asked = _said(db, conversation, "when does my lease end?", "It ends in March (page 121).")
    _read_file(db, alice, conversation, asked, asset_id)
    fact = _learned(db, alice, asked)
    asset_store.delete_user_files(alice.id)

    result, text = _shown(db, alice, fact)
    assert result.status == "matched" and fact.content in text
    (record,) = result.records
    assert record.read_from == ('"lease.pdf", pages 120-128 (the file has since been deleted)',)
    assert "origin" in [e.role for e in record.evidence]
    # A search still finds it, the same way.
    found = recall.render_bundle(recall.search(db, RecallRequest(
        user_id=alice.id, query="lease end", purpose="reply", now=NOW)), now=NOW, zone="Europe/Lisbon")
    assert "the file has since been deleted" in found


def test_only_her_reads_in_that_exchange_count_and_a_failing_file_check_claims_nothing(db, alice, monkeypatch):
    conversation = _conversation(db, alice)
    asset_id = asset_store.save_bytes(alice.id, b"lease text", filename="lease.txt").asset_id
    earlier = _said(db, conversation, "here's my lease", "Got it.")
    _read_file(db, alice, conversation, earlier, asset_id)
    bob = _user(db, "bob")
    bobs = _conversation(db, bob)
    asked = _said(db, conversation, "my lease ends in March", "Noted.")
    # Another user's read under the same message id can never be linked (ownership is checked).
    _read_file(db, bob, bobs, asked, asset_id)
    fact = _learned(db, alice, asked)
    result, text = _shown(db, alice, fact)
    assert result.records[0].read_from == () and "learned while" not in text

    def broken(user_id, asset_id):
        raise OSError("disk unavailable")

    assert attachment_memory.link_reads(db, alice.id, earlier.id, [fact.id]) == 1
    db.commit()
    monkeypatch.setattr(asset_store, "get_record", broken)
    result, _ = _shown(db, alice, fact)
    assert result.records[0].read_from == ('"lease.pdf", pages 120-128',)


def test_two_files_with_one_name_stay_two_sources_when_one_is_deleted(db, alice, monkeypatch):
    conversation = _conversation(db, alice)
    old = asset_store.save_bytes(alice.id, b"old lease", filename="lease.txt").asset_id
    new = asset_store.save_bytes(alice.id, b"new lease", filename="lease.txt").asset_id
    asked = _said(db, conversation, "compare my two leases", "Both end in March.")
    _read_file(db, alice, conversation, asked, old)
    _read_file(db, alice, conversation, asked, new)
    fact = _learned(db, alice, asked)
    # No single-file delete exists yet: remove the first file's record the way one would.
    (asset_store._user_dir(alice.id) / f"{old}.json").unlink()

    result, _ = _shown(db, alice, fact)
    assert result.records[0].read_from == ('"lease.pdf", pages 120-128 (the file has since been deleted)',
                                           f'"lease.pdf", pages 120-128 [file {new}]')
