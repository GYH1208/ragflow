"""Incremental storage for private channel turns. Callers own the transaction and parent row lock."""

import hashlib
import json
import os
import time
from itertools import groupby

from api.db.db_models import ConversationMessage as Message
from api.db.db_models import ConversationReference as Reference
from api.utils.json_encode import CustomJSONEncoder
from common.misc_utils import get_uuid

# Keep each BLOB below 64 KiB and even a fully escaped batch below 1 MiB.
PART_BYTES = 48 * 1024
PARTS_PER_INSERT = 8


def enabled_for_new_chat(conversation_id: str) -> bool:
    try:
        percent = int(os.getenv("HR_PI_ROWS_PERCENT", "0"))
    except ValueError:
        return False
    return 0 < percent <= 100 and int(conversation_id, 16) % 100 < percent


def write_reference(answer_id: str, reference: dict) -> None:
    data = json.dumps(reference, ensure_ascii=False, separators=(",", ":"), cls=CustomJSONEncoder).encode()
    count = (len(data) + PART_BYTES - 1) // PART_BYTES
    for start in range(0, count, PARTS_PER_INSERT):
        batch = [
            {"answer_message": answer_id, "part_no": i, "part_count": count, "payload": data[i * PART_BYTES : (i + 1) * PART_BYTES]}
            for i in range(start, min(start + PARTS_PER_INSERT, count))
        ]
        Reference.insert_many(batch).execute()


def read_references(answer_ids: list[str]) -> dict[str, dict]:
    if not answer_ids:
        return {}
    rows = (
        Reference.select(
            Reference.answer_message, Reference.part_no, Reference.part_count, Reference.payload, Reference.used_chunk_ids
        )
        .where(Reference.answer_message.in_(answer_ids))
        .order_by(Reference.answer_message, Reference.part_no)
        .iterator()
    )
    result = {}
    for answer_id, parts in groupby(rows, key=lambda row: row.answer_message_id):
        items = list(parts)
        if any(item.part_no != i or item.part_count != len(items) for i, item in enumerate(items)):
            raise ValueError("incomplete channel reference")
        result[answer_id] = json.loads(b"".join(item.payload for item in items))
        if isinstance(items[0].used_chunk_ids, list):
            result[answer_id]["used_chunk_ids"] = items[0].used_chunk_ids
    return result


def _key(value: str) -> str:
    # Provider identifiers can exceed index limits or differ only by case.
    return hashlib.sha256(value.encode()).hexdigest()


def _project(row: Message, sender: str) -> dict:
    # Existing Pi history and evidence consumers key both roles by the logical turn.
    return {"id": row.turn_id, "sender_id": sender, "role": row.role, "content": row.content, "created_at": row.event_at}


def _history(question: Message, sender: str) -> tuple[list[dict], list[dict]]:
    scope = (Message.conversation == question.conversation_id) & (Message.actor_key == question.actor_key)
    # The channel window includes the current question.
    previous = list(
        Message.select()
        .where(scope, Message.role == "user", Message.turn_seq < question.turn_seq, Message.turn_status.in_(("finished", "sending")))
        .order_by(Message.turn_seq.desc())
        .limit(3)
    )
    if not previous:
        return [_project(question, sender)], []
    answers = {
        row.reply_to_id: row
        for row in Message.select().where(scope, Message.role == "assistant", Message.turn_id.in_([q.turn_id for q in previous]))
    }
    refs = read_references([row.id for row in answers.values()])
    messages, references = [], []
    for q in reversed(previous):
        answer = answers.get(q.id)
        if not answer or answer.turn_id != q.turn_id:
            continue
        messages.extend((_project(q, sender), _project(answer, sender)))
        if answer.id in refs:
            references.append(refs[answer.id])
    messages.append(_project(question, sender))
    return messages, references


def claim(conversation_id: str, question: dict, attempt: str, lease_seconds: int) -> tuple[str, list[dict], list[dict]]:
    if question.get("chat_type") != "p2p" or not question.get("sender_id"):
        return "skip", [], []
    sender = question["sender_id"]
    actor = _key(sender)
    event = _key(question["business_id"])
    scope = (Message.conversation == conversation_id) & (Message.actor_key == actor)
    now = time.time()
    row = Message.get_or_none(scope, Message.business_key == event)
    if row:
        if row.turn_status in ("sending", "finished") or ((row.claim_until or 0) > now and row.claim_id != attempt):
            return "skip", [], []
        if (
            Message.select()
            .where(scope, Message.turn_seq > row.turn_seq, Message.turn_status.in_(("running", "sending", "finished")))
            .exists()
        ):
            return "skip", [], []
        seq = row.turn_seq
    else:
        # A SELECT FOR UPDATE on the parent serializes sequence allocation for this conversation.
        latest = (
            Message.select(Message.turn_seq)
            .where(Message.conversation == conversation_id)
            .order_by(Message.turn_seq.desc())
            .limit(1)
            .scalar()
        )
        seq = (latest or 0) + 1
    waiting = (
        Message.select()
        .where(scope, Message.turn_seq < seq, Message.turn_status.in_(("waiting", "running", "sending")), Message.claim_until > now)
        .exists()
    )
    if row and waiting and row.claim_id == attempt and (row.claim_until or 0) > now + 30:
        return "wait", [_project(row, sender)], []
    lease = {"claim_id": attempt, "claim_until": now + lease_seconds, "turn_status": "waiting" if waiting else "running"}
    if row:
        Message.update(**lease).where(Message.id == row.id).execute()
    else:
        row = Message.create(
            id=get_uuid(),
            conversation=conversation_id,
            role="user",
            turn_id=question["id"],
            turn_seq=seq,
            actor_key=actor,
            business_key=event,
            content=question["content"],
            event_at=question.get("created_at", now),
            **lease,
        )
    if waiting:
        return "wait", [_project(row, sender)], []
    messages, refs = _history(row, sender)
    return "run", messages, refs


def finish(conversation_id: str, sender: str, turn_id: str, attempt: str, answer: dict, reference: dict) -> bool:
    question = Message.get_or_none(
        Message.conversation == conversation_id,
        Message.turn_id == turn_id,
        Message.role == "user",
        Message.actor_key == _key(sender),
        Message.claim_id == attempt,
        Message.turn_status == "running",
    )
    if not question or (question.claim_until or 0) <= time.time():
        return False
    reply = Message.create(
        id=get_uuid(),
        conversation=conversation_id,
        turn_id=turn_id,
        turn_seq=question.turn_seq,
        actor_key=question.actor_key,
        role="assistant",
        reply_to_id=question.id,
        content=answer["content"],
        event_at=answer.get("created_at", time.time()),
    )
    write_reference(reply.id, dict(reference, message_id=turn_id))
    Message.update(turn_status="sending").where(Message.id == question.id).execute()
    return True


def release(conversation_id: str, turn_id: str, attempt: str) -> None:
    row = Message.get_or_none(
        Message.conversation == conversation_id, Message.turn_id == turn_id, Message.role == "user", Message.claim_id == attempt
    )
    if row:
        state = "finished" if row.turn_status == "sending" else "interrupted"
        Message.update(turn_status=state, claim_id=None, claim_until=None).where(Message.id == row.id).execute()


def update_evidence(conversation_id: str, turn_id: str, chunk_ids: list[str]) -> bool:
    answer = Message.select(Message.id).where(
        Message.conversation == conversation_id, Message.turn_id == turn_id, Message.role == "assistant"
    )
    ids = list(dict.fromkeys(str(cid) for cid in chunk_ids if cid))
    return Reference.update(used_chunk_ids=ids).where(Reference.answer_message.in_(answer), Reference.part_no == 0).execute() == 1
