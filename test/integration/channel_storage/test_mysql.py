"""Opt-in real InnoDB checks. Only uses an empty local hr_pi_test_storage database."""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import peewee
import pytest
from playhouse.migrate import MySQLMigrator

from api.db import db_models
from api.db.db_models import Conversation
from api.db.db_models import ConversationMessage as Message
from api.db.db_models import ConversationReference as Reference
from api.db.services import conversation_service as service
from api.db.services.conversation_service import ConversationService


@pytest.fixture
def mysql_db():
    socket = os.getenv("HR_PI_TEST_MYSQL_SOCKET")
    if not socket:
        pytest.skip("Set HR_PI_TEST_MYSQL_SOCKET to an isolated MySQL 5.7 test socket")
    db = peewee.MySQLDatabase("hr_pi_test_storage", user="root", unix_socket=socket, charset="utf8mb4")
    models = [Conversation, Message, Reference]
    with db.bind_ctx(models), db.connection_context(), pytest.MonkeyPatch.context() as patch:
        assert not db.get_tables(), "Use an empty disposable test database"
        assert db.execute_sql("SELECT @@session.max_allowed_packet").fetchone()[0] == 4 * 1024 * 1024
        patch.setattr(service, "DB", db)
        try:
            db.create_tables(models)
            yield db
        finally:
            db.drop_tables(models, safe=True)


def _claim(cid, event, attempt):
    row = {
        "role": "user",
        "sender_id": "actor",
        "id": attempt,
        "business_id": event,
        "chat_type": "p2p",
        "content": "问题",
        "created_at": time.time(),
    }
    return ConversationService.claim_channel_turn.__wrapped__(ConversationService, cid, row, attempt)


def _finish(cid, turn, attempt, ref):
    return ConversationService.finish_channel_turn.__wrapped__(
        ConversationService, cid, "actor", turn, attempt, {"content": "答案", "created_at": time.time()}, ref
    )


def _release(cid, turn, attempt):
    ConversationService.release_channel_turn.__wrapped__(ConversationService, cid, turn, attempt)


def test_upgrade_keeps_parent_json_and_allows_old_writers(mysql_db):
    # Only the disposable fixture owns this schema. Reproduce the previous table definition.
    mysql_db.execute_sql("ALTER TABLE conversation DROP COLUMN storage_mode")
    insert = "INSERT INTO conversation (id, dialog_id, message, reference) VALUES (%s, 'hr', %s, %s)"
    data = ('[{"role":"user","content":"提问"}]', '[{"chunks":[]}]')
    mysql_db.execute_sql(insert, ("before", *data))
    migrator = MySQLMigrator(mysql_db)
    db_models.migrate_channel_storage(migrator)
    db_models.migrate_channel_storage(migrator)
    mysql_db.execute_sql(insert, ("after", *data))
    rows = mysql_db.execute_sql("SELECT message, reference, storage_mode FROM conversation").fetchall()
    assert list(rows) == [(*data, None), (*data, None)]
    Conversation.delete().where(Conversation.id.in_(["before", "after"])).execute()


def test_concurrent_deliveries_and_large_single_reference(mysql_db):
    parent = Conversation.create(id="race", dialog_id="hr", storage_mode="rows", message=[], reference=[])
    barrier = threading.Barrier(2)

    def compete(attempt):
        with mysql_db.connection_context():
            barrier.wait(timeout=10)
            return _claim(parent.id, "same-event", attempt)[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        states = list(pool.map(compete, ("one", "two")))
    assert sorted(states) == ["run", "skip"]
    winner = ("one", "two")[states.index("run")]
    ref = {"chunks": [{"id": "k", "content": "🙂中'\\\n" * 560_000}]}
    assert _finish(parent.id, winner, winner, ref)
    assert ConversationService.update_reference_evidence.__wrapped__(ConversationService, parent.id, winner, ["k", "k"])
    _release(parent.id, winner, winner)
    assert _claim(parent.id, "same-event", "late")[0] == "skip"
    assert _claim(parent.id, "followup", "next")[2] == [dict(ref, message_id=winner, used_chunk_ids=["k"])]
    assert Message.select().count() == 3
    parent.delete_instance()
    assert not Reference.select().exists() and not Message.select().exists()


@pytest.mark.asyncio
async def test_private_wecom_handler_survives_rollout_shutdown(mysql_db, monkeypatch):
    from api.channels.bootstrap import _make_chat_handler
    from api.channels.core.base import IncomingMessage
    from api.db.services import dialog_service
    from api.db.services.chat_channel_service import ChatChannelService

    # Bind the actual service decorators to the disposable socket, including worker threads.
    for name in ("save", "get_or_create_for_channel", "claim_channel_turn", "finish_channel_turn", "release_channel_turn"):
        method = getattr(ConversationService, name).__wrapped__
        monkeypatch.setattr(ConversationService, name, classmethod(mysql_db.connection_context()(method)))
    for key, value in {
        "HR_PI_TENANT_ID": "tenant",
        "HR_PI_DIALOG_ID": "hr",
        "HR_PI_ENABLED": "1",
        "HR_PI_ROWS_PERCENT": "100",
    }.items():
        monkeypatch.setenv(key, value)
    binding = SimpleNamespace(chat_id="hr", tenant_id="tenant")
    dialog = SimpleNamespace(id="hr", tenant_id="tenant", kb_ids=["kb"], prompt_config={})
    monkeypatch.setattr(ChatChannelService, "get_by_id", lambda *_: (True, binding))
    monkeypatch.setattr(dialog_service.DialogService, "get_by_id", lambda *_: (True, dialog))
    history, sent = [], []

    async def chat(dia, messages, stream, **kwargs):
        history.append(([item["content"] for item in messages], kwargs["_pi_history"]))
        yield {
            "answer": "answer [ID:0]",
            "reference": {"chunks": [{"id": "k", "document_id": "doc", "dataset_id": "kb"}]},
            "final": True,
        }

    async def send_stream(outgoing, stream_id, finish):
        if finish:
            sent.append(outgoing.reply_to_message_id)
        return True

    monkeypatch.setattr(dialog_service, "async_chat", chat)
    channel = SimpleNamespace(
        channel_id="wecom",
        account_id="bot",
        supports_streaming=True,
        supports_source_files=False,
        supports_reference_images=False,
        hides_reference_markers=False,
        send_stream=send_stream,
    )
    handler = _make_chat_handler(channel)

    def event(req, business, text):
        return IncomingMessage("wecom", "bot", "actor", "p2p", req, "actor", text, business_id=business)

    await handler(event("req1", "first", "question"))
    monkeypatch.setenv("HR_PI_ROWS_PERCENT", "0")
    await handler(event("req2", "first", "duplicate"))
    await handler(event("req3", "second", "followup"))
    assert sent == ["req1", "req3"]
    assert history[-1][0] == ["question", "answer [ID:0]", "followup"]
    assert history[-1][1].chunks[0]["id"] == "k"
    parent = Conversation.get()
    assert parent.storage_mode == "rows" and parent.message == parent.reference == []
    assert Message.select().count() == 4
    parent.delete_instance()


def test_10000_turns_on_4_mib_mysql(mysql_db):
    parent = Conversation.create(id="long", dialog_id="hr", storage_mode="rows", message=[], reference=[])
    ref = {"chunks": [{"id": "chunk", "content": "中文引用" * 128}]}
    started = time.monotonic()

    def backward_reads():
        return int(mysql_db.execute_sql("SHOW SESSION STATUS LIKE 'Handler_read_prev'").fetchone()[1])

    before = backward_reads()
    for i in range(10_000):
        tid = f"turn-{i:05}"
        status, messages, refs = _claim(parent.id, tid, tid)
        assert status == "run" and messages[-1]["id"] == tid
        assert [r["message_id"] for r in refs] == [f"turn-{j:05}" for j in range(max(0, i - 3), i)]
        assert _finish(parent.id, tid, tid, ref)
        _release(parent.id, tid, tid)
        if (i + 1) % 1000 == 0:
            after = backward_reads()
            # The last sequence and three recent answers must take bounded index reads.
            assert after - before < 30_000
            print(f"{i + 1} turns in {time.monotonic() - started:.1f}s, last 1000 used {after - before} backward reads", flush=True)
            before = after
    assert _claim(parent.id, "turn-00000", "repeat")[0] == "skip"
    assert Message.select().count() == 20_000
    assert Reference.select().count() == 10_000
    assert Conversation.select().count() == 1
    saved = Conversation.get_by_id(parent.id)
    assert (saved.message, saved.reference) == ([], [])
