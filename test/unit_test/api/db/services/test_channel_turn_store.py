import time

import peewee
import pytest

from api.db.db_models import Conversation
from api.db.db_models import ConversationMessage as Message
from api.db.db_models import ConversationReference as Reference
from api.db.services import channel_turn_store as store
from api.db.services import conversation_service as service
from api.db.services.conversation_service import ConversationService
from api.db.services.hr_pi_service import PiHistory


@pytest.fixture
def channel_db(monkeypatch):
    db = peewee.SqliteDatabase(":memory:", pragmas={"foreign_keys": 1})
    monkeypatch.setattr(service, "DB", db)
    monkeypatch.setattr(peewee.ModelSelect, "for_update", lambda self: self)
    models = [Conversation, Message, Reference]
    with db.bind_ctx(models), db.connection_context():
        db.create_tables(models)
        Conversation.create(id="c", dialog_id="hr", storage_mode="rows", message=[], reference=[])
        yield db


def call(method, *args):
    # The test database owns the connection instead of the production connection decorator.
    return method.__wrapped__(ConversationService, "c", *args)


def claim(event, attempt, actor="sender", text=None):
    return call(
        ConversationService.claim_channel_turn,
        {
            "id": attempt,
            "role": "user",
            "chat_type": "p2p",
            "sender_id": actor,
            "business_id": event,
            "content": text or event,
            "created_at": time.time(),
        },
        attempt,
    )


def finish(turn, attempt, actor="sender", reference=None):
    return call(
        ConversationService.finish_channel_turn,
        actor,
        turn,
        attempt,
        {"content": "answer [ID:0]", "created_at": time.time()},
        reference or {},
    )


def release(turn, attempt):
    call(ConversationService.release_channel_turn, turn, attempt)


def test_reference_round_trip_and_cascade(channel_db):
    q = Message.create(
        id="m1", conversation="c", turn_id="t", turn_seq=1, role="user", actor_key="a", content="question", event_at=1000
    )
    answer = Message.create(
        id="m2",
        conversation="c",
        turn_id="t",
        turn_seq=1,
        role="assistant",
        actor_key="a",
        reply_to_id=q.id,
        content="reply",
        event_at=1001,
    )
    small = {"chunks": [{"id": "s", "content": "普通引用"}], "pi_document": {"document_id": "d"}}
    store.write_reference(answer.id, small)
    assert Reference.select().count() == 1
    assert store.read_references([answer.id]) == {"m2": small}
    large = {"unknown": [True, None], "chunks": [{"id": "c", "content": "中🙂\\'\"" * 500_000}]}
    Reference.delete().execute()
    store.write_reference(answer.id, large)
    assert Reference.select().count() > 80
    assert max(len(part.payload) for part in Reference.select()) <= 48 * 1024
    assert store.read_references([answer.id]) == {"m2": large}
    Reference.delete().where(Reference.part_no == 1).execute()
    with pytest.raises(ValueError, match="incomplete"):
        store.read_references([answer.id])
    Conversation.delete().execute()
    assert Message.select().count() == Reference.select().count() == 0


def test_unique_turn_role_and_scoped_event_key(channel_db):
    attrs = {"conversation": "c", "role": "user", "actor_key": "a", "content": "q", "event_at": 1}
    Message.create(id="m1", turn_id="t", turn_seq=1, business_key="e", **attrs)
    with pytest.raises(peewee.IntegrityError):
        Message.create(id="m2", turn_id="x", turn_seq=2, business_key="e", **attrs)
    with pytest.raises(peewee.IntegrityError):
        Message.create(id="m3", turn_id="t", turn_seq=3, **attrs)
    Message.create(id="m4", turn_id="y", turn_seq=4, **attrs)
    Message.create(id="m5", turn_id="z", turn_seq=5, **attrs)


def test_incremental_claim_history_evidence_and_deduplication(channel_db):
    for i in range(6):
        tid = f"t{i}"
        status, messages, refs = claim(f"evt{i}", tid)
        assert status == "run"
        assert [m["id"] for m in messages if m["role"] == "user"] == [f"t{j}" for j in range(max(i - 3, 0), i + 1)]
        assert [r["message_id"] for r in refs] == [f"t{j}" for j in range(max(i - 3, 0), i)]
        if i:
            assert [m["role"] for m in messages[-3:]] == ["user", "assistant", "user"]
            assert refs[-1]["used_chunk_ids"] == [str(i - 1)]
            assert PiHistory.from_conversation(messages, refs).chunks[0]["id"] == str(i - 1)
        ref = {"chunks": [{"id": str(i), "document_id": "doc", "dataset_id": "kb"}], "pi_document": {"document_id": "doc"}}
        assert finish(tid, tid, reference=ref)
        assert not finish(tid, tid)
        assert call(ConversationService.update_reference_evidence, tid, [str(i), str(i)])
        release(tid, tid)
    assert claim("evt0", "redelivery") == ("skip", [], [])
    assert not call(ConversationService.update_reference_evidence, "missing", ["0"])
    assert Message.select().count() == 12
    assert Reference.select().count() == 6
    for a in Message.select().where(Message.role == "assistant"):
        q = Message.get_by_id(a.reply_to_id)
        assert a.id != q.id and a.id != a.turn_id and q.id != q.turn_id
        assert q.turn_id == a.turn_id and q.turn_seq == a.turn_seq
        assert q.turn_status == "finished" and q.claim_id is None
    parent = Conversation.get_by_id("c")
    assert (parent.message, parent.reference) == ([], [])
    assert Conversation.select().count() == 1


def test_wait_recovery_and_actor_isolation(channel_db, monkeypatch):
    clock = [2000]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    assert claim("e", "t")[0] == "run"
    assert claim("e", "repeat")[0] == "skip"
    assert claim("next", "next")[0] == "wait"
    assert claim("e", "other", actor="b")[0] == "run"
    assert not finish("t", "t", actor="b")
    assert finish("other", "other", actor="b", reference={"pi_export": {"secret": "other"}})
    release("other", "other")
    clock[0] += 301
    status, messages, refs = claim("e", "retry", text="changed")
    assert status == "run" and messages[-1]["id"] == "t"
    assert messages[-1]["content"] == "e" and len(messages) == 1 and not refs
    assert not finish("t", "t")
    release("t", "t")
    assert finish("t", "retry")
    assert claim("next", "retry-next")[0] == "wait"
    release("t", "retry")
    status, messages, refs = claim("next", "retry-next")
    assert status == "run" and messages[-1]["id"] == "next"
    assert [m["id"] for m in messages] == ["t", "t", "next"]
    assert [r["message_id"] for r in refs] == ["t"]
    release("next", "retry-next")
    assert claim("new", "new")[0] == "run"
    assert claim("next", "late")[0] == "skip"
    assert claim("e", "late2")[0] == "skip"


def test_failed_write_rolls_back_answer_before_fallback(channel_db, monkeypatch):
    claim("e", "t")
    original = store.write_reference

    def fail(answer_id, ref):
        original(answer_id, ref)
        raise RuntimeError("disk failure")

    with monkeypatch.context() as ctx:
        ctx.setattr(store, "write_reference", fail)
        with pytest.raises(RuntimeError, match="disk failure"):
            finish("t", "t", reference={"chunks": [{"id": "partial"}]})
    assert Message.select().count() == 1 and Reference.select().count() == 0
    assert Message.get().turn_status == "running"
    assert finish("t", "t")
    assert not finish("t", "t")
    assert Message.select().count() == 2


def test_cannot_send_or_overwrite_an_expired_answer(channel_db, monkeypatch):
    clock = [2000]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    claim("e", "t")
    clock[0] += 301
    assert not finish("t", "t")
    assert claim("e", "retry")[0] == "run"
    assert finish("t", "retry")
    clock[0] += 301
    assert claim("e", "new-attempt")[0] == "skip"
    assert claim("new", "new")[0] == "run"
    assert Message.select().where(Message.role == "assistant").count() == 1


def test_only_new_eligible_chats_opt_in_and_choices_survive_flag_changes(channel_db, monkeypatch):
    monkeypatch.setattr(ConversationService, "save", lambda **kwargs: Conversation.create(**kwargs))

    def get(chat, eligible=True):
        return ConversationService.get_or_create_for_channel.__wrapped__(ConversationService, "hr", "bot", chat, private_hr=eligible)

    monkeypatch.delenv("HR_PI_ROWS_PERCENT", raising=False)
    assert get("existing").storage_mode is None
    monkeypatch.setenv("HR_PI_ROWS_PERCENT", "100")
    assert get("existing").storage_mode is None
    assert get("group", False).storage_mode is None
    new = get("eligible")
    assert new.storage_mode == "rows" and new.message == [] and new.reference == []
    monkeypatch.setenv("HR_PI_ROWS_PERCENT", "0")
    assert get("eligible").storage_mode == "rows"
    assert get("later").storage_mode is None
    for bad in ("-1", "101", "true"):
        monkeypatch.setenv("HR_PI_ROWS_PERCENT", bad)
        assert get("bad-" + bad).storage_mode is None


def test_replaced_waiter_cannot_resume_an_old_branch(channel_db, monkeypatch):
    clock = [2000]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    assert claim("e", "t")[0] == "run"
    assert claim("waiting", "w")[0] == "wait"
    clock[0] += 301
    assert claim("new", "new")[0] == "run"
    assert claim("waiting", "w2")[0] == "skip"


def test_dashboard_counts_each_turn_once_without_loading_answers(channel_db, monkeypatch):
    from api.db.services.chat_analytics_service import ChatAnalyticsService, iter_user_questions

    Conversation.create(id="legacy", dialog_id="hr", message=[{"role": "user", "created_at": 1000}])
    claim("event", "tid")
    assert finish("tid", "tid", reference={"chunks": [{"content": "secret"}]})
    release("tid", "tid")
    assert claim("event", "repeat")[0] == "skip"
    claim("second", "t2")
    rows = ChatAnalyticsService._load_conversation_rows(Conversation, ["hr"])
    times = [t for row in rows for t in iter_user_questions(row)]
    assert len(times) == 3 and all(times)
    assert "secret" not in repr(rows) and "answer" not in repr(rows)
    assert not ChatAnalyticsService._load_conversation_rows(Conversation, ["unrelated"])


def test_sequence_allocation_reads_only_the_latest_row(channel_db, monkeypatch):
    queries = []
    execute = channel_db.execute_sql

    def record(sql, *args, **kwargs):
        if sql.startswith("SELECT") and "turn_seq" in sql and "ORDER BY" in sql:
            queries.append(sql)
        return execute(sql, *args, **kwargs)

    monkeypatch.setattr(channel_db, "execute_sql", record)
    assert claim("event", "t")[0] == "run"
    assert queries and all("LIMIT" in sql for sql in queries)


def test_late_evidence_updates_only_the_first_part_metadata(channel_db, monkeypatch):
    claim("event", "turn")
    ref = {"chunks": [{"id": "a", "content": "policy" * 50_000}], "used_chunk_ids": ["old"]}
    assert finish("turn", "turn", reference=ref)
    original = list(Reference.select(Reference.payload).order_by(Reference.part_no).tuples())
    assert len(original) > 1
    monkeypatch.setattr(store, "write_reference", lambda *args: pytest.fail("Rewrote the reference payload"))
    assert call(ConversationService.update_reference_evidence, "turn", ["a", "a"])
    assert list(Reference.select(Reference.payload).order_by(Reference.part_no).tuples()) == original
    release("turn", "turn")
    assert claim("followup", "next")[2] == [dict(ref, used_chunk_ids=["a"], message_id="turn")]


def test_storage_mode_rejects_group_event_at_claim(channel_db):
    group = {"id": "t", "role": "user", "chat_type": "group", "sender_id": "sender", "business_id": "event", "content": "question"}
    assert call(ConversationService.claim_channel_turn, group, "t") == ("skip", [], [])
    assert not Message.select().exists()
