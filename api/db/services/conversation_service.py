#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
import asyncio
import hashlib
import json
import logging
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from itertools import pairwise
from uuid import uuid4
from weakref import WeakValueDictionary

from peewee import fn

from api.db.db_models import DB, Conversation
from api.db.services import channel_turn_store
from api.db.services import hr_pi_service as hr_pi
from api.db.services.api_service import API4ConversationService
from api.db.services.common_service import CommonService
from api.db.services.dialog_service import DialogService, async_chat
from api.utils.chat_message_utils import stamp_user_message
from api.utils.json_encode import json_dumps
from common.constants import StatusEnum
from common.misc_utils import get_uuid
from common.time_utils import current_timestamp, get_format_time
from rag.prompts.generator import chunks_format

logger = logging.getLogger(__name__)


_session_locks = WeakValueDictionary()


@asynccontextmanager
async def session_turn_lock(service, session_id):
    """Serialize generation across workers without holding database transactions open."""
    from rag.utils.redis_conn import RedisDistributedLock

    name = f"hr-pi:session:{service.model._meta.table_name}:{session_id}"
    local = _session_locks.setdefault((asyncio.get_running_loop(), name), asyncio.Lock())
    async with local:
        lock = RedisDistributedLock(name, timeout=300, blocking_timeout=.25)
        pending = None
        try:
            async with asyncio.timeout(300):
                while True:
                    pending = asyncio.create_task(asyncio.to_thread(lock.acquire))
                    acquired = await asyncio.shield(pending)
                    pending = None
                    if acquired:
                        break
                    await asyncio.sleep(.1)
            async with asyncio.timeout(295):
                yield
        finally:
            if pending is not None:
                await pending
            await asyncio.to_thread(lock.release)


class ConversationService(CommonService):
    model = Conversation

    @staticmethod
    def session_owner(user_id, access):
        if access.api_caller and access.headers:
            identity = json.dumps(access.headers, sort_keys=True)
            return "api:" + hashlib.sha256(identity.encode()).hexdigest()
        return user_id

    @staticmethod
    @DB.connection_context()
    def commit_session_turn(service, original, completed):
        model = service.model
        with DB.atomic():
            row = model.select().where(model.id == original.id).for_update().first()
            if (not row or row.dialog_id != original.dialog_id or row.user_id != original.user_id
                    or row.message != original.message or row.reference != original.reference):
                raise ValueError("Session changed. Reload this conversation and retry.")
            row.message = completed.message
            row.reference = completed.reference
            fields = [model.message, model.reference]
            if service is API4ConversationService:
                row.round = (row.round or 0) + 1
                fields.append(model.round)
            row.save(only=fields)

    @classmethod
    async def session_answers(cls, dialog, baseline, submitted, stream, *, replace=False, access,
                              embedded=False, public_session=None, chat=None, options=None):
        """Project the active branch after admission and publish a completed turn atomically."""
        service = API4ConversationService if embedded else cls
        session_id = baseline.id
        public_session = public_session or session_id
        question = submitted[-1]
        message_id = question.get("id")
        if not isinstance(message_id, str) or not message_id or len(message_id) > 128:
            raise ValueError("Invalid message ID.")
        chat = chat or async_chat
        if access.allowed is not None and not set(dialog.kb_ids or []).issubset(access.allowed):
            raise ValueError("This credential cannot access this assistant's datasets.")
        # Headers and source handles come from the authenticated route.
        kwargs = {k: v for k, v in (options or {}).items() if not k.startswith("_pi_")}
        kwargs["_pi_access"] = access
        if access.api_caller and not str(baseline.user_id or "").startswith("api:"):
            # Legacy sessions predate key ownership. They cannot safely store or replay a key holder's turn.
            async for ans in chat(dialog, submitted, stream, session_id=session_id, **kwargs):
                yield structure_answer(None, ans, message_id, public_session)
            return

        async with session_turn_lock(service, session_id):
            ok, old = await asyncio.to_thread(service.get_by_id, session_id)
            if not ok or old.dialog_id != dialog.id or old.user_id != baseline.user_id:
                raise ValueError("Session does not belong to this user.")
            saved = old.message or []
            refs = old.reference or []
            working = deepcopy(old)

            def turns(items):
                return [(m.get("role"), m.get("id"), m.get("content")) for m in items if m.get("id") and m.get("role") in {"assistant", "user"}]

            # A key can represent many employees, even when the key owns this session.
            # Bind replay to the complete request context, including scope-changing options.
            signature = hashlib.sha256(json.dumps(
                [sorted(dialog.kb_ids or []), getattr(dialog, "meta_data_filter", None),
                 [{k: m[k] for k in ("role", "id", "content", "files", "doc_ids") if k in m}
                  for m in (submitted if access.api_caller else [question])],
                 {k: v for k, v in kwargs.items() if not k.startswith("_")}],
                sort_keys=True, default=str,
            ).encode()).hexdigest()
            previous = next((m for m in saved if m.get("role") == "user" and m.get("id") == message_id), None)
            if previous and previous.get("content") == question.get("content"):
                replay = next((m for m in saved if m.get("role") == "assistant" and m.get("id") == message_id), None)
                if previous.get("_request_hash") != signature:
                    raise ValueError("Message ID already used in another request.")
                if replay and replace and not access.api_caller:
                    previous_index = saved.index(previous)
                    if turns(submitted[:-1]) != turns(saved[:previous_index]):
                        raise ValueError("Session changed. Reload this conversation and retry.")
                if replay:
                    ref = next((r for r in refs if isinstance(r, dict) and r.get("message_id") == message_id), {})
                    yield {"answer": replay["content"], "reference": ref, "audio_binary": None,
                           "id": message_id, "session_id": public_session, "final": True}
                    return
            old_turns = turns(baseline.message or [])
            current_turns = turns(saved)
            prefix = turns(submitted[:-1])
            if replace and not access.api_caller and prefix != old_turns:
                if current_turns != old_turns or current_turns[:len(prefix)] != prefix:
                    raise ValueError("Session changed. Reload this conversation and retry.")
                confirmed = hr_pi.PiHistory.confirmed_prefix(submitted[:-1], saved)
                kept = {m.get("id") for m in confirmed if m.get("role") == "assistant"}
                prologue = saved[:1] if saved and saved[0].get("role") == "assistant" and not saved[0].get("id") else []
                working.message = [*prologue, *confirmed]
                working.reference = [r for r in refs if isinstance(r, dict) and r.get("message_id") in kept]
            elif replace and not access.api_caller and current_turns[:len(old_turns)] != old_turns:
                raise ValueError("Session changed. Reload this conversation and retry.")
            if previous and any(m.get("id") == message_id for m in working.message or []):
                raise ValueError("Message ID already used. Give the edited question a new ID.")
            current = {k: v for k, v in question.items() if not k.startswith("_")}
            current["_request_hash"] = signature
            working.message = [*(working.message or []), current]
            history = submitted if access.api_caller else [m for m in working.message if m.get("role") in {"assistant", "user"}]
            while history and history[0].get("role") != "user":
                history = history[1:]
            if hr_pi.enabled(dialog):
                kwargs["_pi_history"] = hr_pi.PiHistory() if access.api_caller else hr_pi.PiHistory.from_conversation(history, working.reference)
            history = [{k: v for k, v in m.items() if not k.startswith("_")} for m in history]
            working.reference = [*(working.reference or []), {"chunks": [], "doc_aggs": []}]
            async for ans in chat(dialog, history, stream, session_id=session_id, **kwargs):
                final = ans.get("final", True)
                reply = structure_answer(working, ans, message_id, public_session)
                if final:
                    await asyncio.to_thread(cls.commit_session_turn, service, old, working)
                    yield reply
                    return
                if stream:
                    yield reply
            raise ValueError("The response was interrupted. Retry this turn.")

    @staticmethod
    def _merge_reference_evidence(
        references,
        message_id,
        used_chunk_ids,
    ):
        merged = [
            dict(reference) if isinstance(reference, dict) else reference
            for reference in (references or [])
        ]
        stable_ids = list(dict.fromkeys(
            str(chunk_id)
            for chunk_id in used_chunk_ids
            if chunk_id
        ))
        for index, reference in enumerate(merged):
            if not isinstance(reference, dict):
                continue
            if str(reference.get("message_id") or "") != str(message_id):
                continue
            reference["used_chunk_ids"] = stable_ids
            merged[index] = reference
            return merged, True
        return merged, False

    @classmethod
    @DB.connection_context()
    def update_reference_evidence(
        cls,
        conversation_id,
        message_id,
        used_chunk_ids,
    ):
        with DB.atomic():
            conversation = (
                cls.model.select()
                .where(cls.model.id == conversation_id)
                .for_update()
                .first()
            )
            if conversation is None:
                return False
            if getattr(conversation, "storage_mode", None) == "rows":
                return channel_turn_store.update_evidence(conversation_id, message_id, used_chunk_ids)
            references, found = cls._merge_reference_evidence(
                conversation.reference,
                message_id,
                used_chunk_ids,
            )
            if not found:
                return False
            updated = (
                cls.model.update(
                    reference=references,
                    update_time=current_timestamp(),
                    update_date=get_format_time(),
                )
                .where(cls.model.id == conversation_id)
                .execute()
            )
            return updated == 1

    @classmethod
    @DB.connection_context()
    def get_list(cls, dialog_id, page_number, items_per_page, orderby, desc, id, name, user_id=None):
        sessions = cls.model.select().where(cls.model.dialog_id == dialog_id, cls.model.storage_mode.is_null())
        if id:
            sessions = sessions.where(cls.model.id == id)
        if name:
            sessions = sessions.where(cls.model.name == name)
        if user_id:
            sessions = sessions.where(cls.model.user_id == user_id)
        if desc:
            sessions = sessions.order_by(cls.model.getter_by(orderby).desc())
        else:
            sessions = sessions.order_by(cls.model.getter_by(orderby).asc())

        if items_per_page > 0:
            sessions = sessions.paginate(page_number, items_per_page)

        return list(sessions.dicts())

    @classmethod
    @DB.connection_context()
    def get_or_create_for_channel(cls, dialog_id, channel_id, chat_id, name=None, *, private_hr=False):
        """Find or create the conversation backing one channel end-user chat.

        A chat_channel is bound to a dialog; each end-user chat on that channel
        keeps separate conversation history for each connected dialog. The
        deterministic id includes the dialog so reconnecting a channel does not
        leak history from the previously connected assistant. Conversations
        created with the legacy (channel_id, chat_id) id remain reusable while
        they still belong to the currently connected dialog.
        """
        conv_id = hashlib.md5(f"{dialog_id}:{channel_id}:{chat_id}".encode("utf-8")).hexdigest()[:32]
        conv = cls.model.get_or_none(cls.model.id == conv_id)
        if conv is not None:
            return conv if conv.dialog_id == dialog_id else None

        legacy_id = hashlib.md5(f"{channel_id}:{chat_id}".encode("utf-8")).hexdigest()[:32]
        legacy_conv = cls.model.get_or_none(cls.model.id == legacy_id)
        if legacy_conv is not None and legacy_conv.dialog_id == dialog_id:
            return legacy_conv

        from peewee import IntegrityError

        try:
            cls.save(
                id=conv_id,
                dialog_id=dialog_id,
                name=name or f"channel:{channel_id}:{chat_id}",
                storage_mode="rows" if private_hr and channel_turn_store.enabled_for_new_chat(conv_id) else None,
                message=[],
                reference=[],
            )
        except IntegrityError:
            winner = cls.model.get_or_none(cls.model.id == conv_id)
            if winner is None:
                raise
            return winner if winner.dialog_id == dialog_id else None
        return cls.model.get_or_none(cls.model.id == conv_id)

    # A crashed worker may be replaced until a final reply has been committed.
    # A later worker cannot publish using an expired claim.
    CHANNEL_CLAIM_SECONDS = 300
    # The MySQL driver escapes serialized JSON a second time. Leave room for
    # that expansion, the newest answer and its sources in the same UPDATE.
    CHANNEL_PAGE_BYTES = 512 * 1024

    @classmethod
    def _archived_delivery(cls, conv, sender, business_id):
        if business_id.startswith("arrival:"):
            return False
        # Only load candidate pages. Confirm both the actor and exact event ID
        # in the decoded message, just as for the live conversation.
        pages = cls.model.select(cls.model.message).where(
            cls.model.dialog_id == conv.dialog_id,
            cls.model.name == f"channel-history:{conv.id}",
            fn.COALESCE(cls.model.message, "[]").contains(json_dumps(business_id)),
        )
        return any(
            row.get("role") == "user" and row.get("business_id") == business_id and row.get("sender_id") == sender
            for page in pages for row in page.message
        )

    @classmethod
    def _page_private_history(cls, conv):
        """Move completed turns to ordinary history rows under the active row's transaction and lock."""
        messages = conv.message or []
        starts = [i for i, m in enumerate(messages) if m.get("role") == "user"]
        if len(starts) <= 4 or len(json_dumps([messages, conv.reference])) <= 2 * cls.CHANNEL_PAGE_BYTES:
            return False
        # The prompt and source picker both use at most four previous turns.
        cut = starts[-4]
        if any(m.get("claim_until", 0) > time.time() for m in messages[:cut]):
            return False
        recent = messages[cut:]
        recent_ids = {m["id"] for m in recent if m.get("id")}
        archived_ids = {m["id"] for m in messages[:cut] if m.get("id")}
        by_turn = {}
        retained = []
        for ref in conv.reference or []:
            mid = ref.get("message_id") if isinstance(ref, dict) else None
            if mid in recent_ids:
                retained.append(ref)
            else:
                by_turn.setdefault(mid if mid in archived_ids else None, []).append(ref)

        def archive(rows, refs):
            # Older channel messages have no provider event IDs to deduplicate.
            suffix = "" if any(m.get("business_id") for m in rows) else ":legacy"
            cls.model.create(
                id=get_uuid(), dialog_id=conv.dialog_id, user_id=conv.user_id,
                name=f"channel-history:{conv.id}{suffix}", message=rows, reference=refs,
            )

        page = []
        sources = by_turn.pop(None, [])  # Preserve unlinked legacy sources without attributing them to the new turn.
        size = len(json_dumps(sources))
        starts[0] = 0  # Include an optional opening message.
        for left, right in pairwise(starts):
            if left >= cut:
                break
            turn = messages[left:right]
            refs = [ref for msg in turn for ref in by_turn.pop(msg.get("id"), [])]
            length = len(json_dumps([turn, refs]))
            if page and size + length > cls.CHANNEL_PAGE_BYTES:
                archive(page, sources)
                page, sources, size = [], [], 0
            page.extend(turn)
            sources.extend(refs)
            size += length
        archive(page, sources)
        conv.message, conv.reference = recent, retained
        return True

    @classmethod
    @DB.connection_context()
    def claim_channel_turn(cls, conversation_id, message, attempt):
        """Return the owned turn when waiting, including the eligible prefix only once granted."""
        sender = message["sender_id"]
        business_id = message["business_id"]
        now = time.time()
        with DB.atomic():
            conv = cls.model.select().where(cls.model.id == conversation_id).for_update().first()
            if not conv:
                return "skip", [], []
            if getattr(conv, "storage_mode", None) == "rows":
                return channel_turn_store.claim(conversation_id, message, attempt, cls.CHANNEL_CLAIM_SECONDS)
            messages = list(conv.message or [])
            waiting = False
            paged = False
            index = len(messages)
            for i, row in enumerate(messages):
                if row.get("role") != "user" or row.get("sender_id") != sender:
                    continue
                if row.get("business_id") == business_id:
                    index = i
                    break
                if row.get("turn_status") in {"waiting", "running", "sending"} and row.get("claim_until", 0) > now:
                    waiting = True

            if index < len(messages):
                row = messages[index]
                if row.get("turn_status") in {"sending", "finished"}:
                    return "skip", [], []
                if row.get("claim_until", 0) > now and row.get("claim_id") != attempt:
                    return "skip", [], []
                # A late retry must not amend an earlier branch after a newer question ran.
                if any(m.get("sender_id") == sender and m.get("role") == "user"
                       and m.get("turn_status") in {"running", "sending", "finished"} for m in messages[index + 1:]):
                    return "skip", [], []
                if waiting and row.get("claim_id") == attempt and row.get("claim_until", 0) > now + 30:
                    return "wait", [row], []
            else:
                if message.get("chat_type") == "p2p":
                    if cls._archived_delivery(conv, sender, business_id):
                        return "skip", [], []
                    if not waiting and cls._page_private_history(conv):
                        paged = True
                        messages = list(conv.message)
                        index = len(messages)
                row = dict(message)
                messages.append(row)
            row.update(claim_id=attempt, claim_until=now + cls.CHANNEL_CLAIM_SECONDS,
                       turn_status="waiting" if waiting else "running")
            conv.message = messages
            conv.save(only=[cls.model.message, cls.model.reference] if paged else [cls.model.message])
            if waiting:
                return "wait", [row], []
            prefix = [m for m in messages[:index] if m.get("turn_status") not in {"waiting", "running", "interrupted"}]
            return "run", prefix + [row], list(conv.reference or [])

    @classmethod
    @DB.connection_context()
    def finish_channel_turn(cls, conversation_id, sender, turn_id, attempt, answer, reference):
        """Commit a fenced reply next to its question before sending the final channel message."""
        with DB.atomic():
            conv = cls.model.select().where(cls.model.id == conversation_id).for_update().first()
            if not conv:
                return False
            if getattr(conv, "storage_mode", None) == "rows":
                return channel_turn_store.finish(conversation_id, sender, turn_id, attempt, answer, reference)
            messages = list(conv.message or [])
            for index, row in enumerate(messages):
                if row.get("id") != turn_id or row.get("role") != "user" or row.get("sender_id") != sender:
                    continue
                if (row.get("claim_id") != attempt or row.get("turn_status") != "running"
                        or row.get("claim_until", 0) <= time.time()):
                    return False
                row["turn_status"] = "sending"
                messages.insert(index + 1, dict(answer, id=turn_id, role="assistant", sender_id=sender))
                conv.message = messages
                references = list(conv.reference or [])
                later = {m.get("id") for m in messages[index + 2:] if m.get("role") == "assistant"}
                position = next(
                    (i for i, ref in enumerate(references)
                     if isinstance(ref, dict) and ref.get("message_id") in later),
                    len(references),
                )
                references.insert(position, dict(reference, message_id=turn_id))
                conv.reference = references
                conv.save(only=[cls.model.message, cls.model.reference])
                return True
            return False

    @classmethod
    @DB.connection_context()
    def release_channel_turn(cls, conversation_id, turn_id, attempt):
        """Release the sender after all delivery work, including an image, has ended."""
        with DB.atomic():
            conv = cls.model.select().where(cls.model.id == conversation_id).for_update().first()
            if not conv:
                return
            if getattr(conv, "storage_mode", None) == "rows":
                return channel_turn_store.release(conversation_id, turn_id, attempt)
            for row in conv.message or []:
                if row.get("id") == turn_id and row.get("claim_id") == attempt:
                    if row.get("turn_status") == "sending":
                        row["turn_status"] = "finished"
                    elif row.get("turn_status") in {"waiting", "running"}:
                        row["turn_status"] = "interrupted"
                    row.pop("claim_id", None)
                    row.pop("claim_until", None)
                    conv.save(only=[cls.model.message])
                    return

    @classmethod
    @DB.connection_context()
    def get_all_conversation_by_dialog_ids(cls, dialog_ids):
        sessions = cls.model.select().where(cls.model.dialog_id.in_(dialog_ids))
        sessions.order_by(cls.model.create_time.asc())
        offset, limit = 0, 100
        res = []
        while True:
            s_batch = sessions.offset(offset).limit(limit)
            _temp = list(s_batch.dicts())
            if not _temp:
                break
            res.extend(_temp)
            offset += limit
        return res


def structure_answer(conv, ans, message_id, session_id):
    reference = ans["reference"]
    if not isinstance(reference, dict):
        reference = {}
        ans["reference"] = {}
    is_final = ans.get("final", True)

    chunk_list = chunks_format(reference)

    reference["message_id"] = message_id
    reference["chunks"] = chunk_list
    ans["id"] = message_id
    ans["session_id"] = session_id

    if not conv:
        return ans

    if not conv.message:
        conv.message = []
    content = ans["answer"]
    if ans.get("start_to_think"):
        content = "<think>"
    elif ans.get("end_to_think"):
        content = "</think>"

    if not conv.message or conv.message[-1].get("role", "") != "assistant":
        conv.message.append({"role": "assistant", "content": content, "created_at": time.time(), "id": message_id})
    else:
        if is_final:
            if ans.get("answer"):
                conv.message[-1] = {"role": "assistant", "content": ans["answer"], "created_at": time.time(), "id": message_id}
            else:
                conv.message[-1]["created_at"] = time.time()
                conv.message[-1]["id"] = message_id
        else:
            conv.message[-1]["content"] = (conv.message[-1].get("content") or "") + content
            conv.message[-1]["created_at"] = time.time()
            conv.message[-1]["id"] = message_id
    if conv.reference:
        should_update_reference = is_final or bool(reference.get("chunks")) or bool(reference.get("doc_aggs"))
        if should_update_reference:
            conv.reference[-1] = reference
    return ans


async def _target_completion(dialog, conv, question, stream, access, options, public_session=None):
    message_id = options.pop("message_id", None) or uuid4().hex
    if not isinstance(message_id, str) or len(message_id) > 128:
        raise ValueError("Invalid message ID.")
    current = stamp_user_message({"id": message_id, "role": "user", "content": question})
    if isinstance(options.get("files"), list):
        current["files"] = options["files"]
    try:
        async for answer in ConversationService.session_answers(
            dialog, conv, [current], stream, access=access, embedded=public_session is not None,
            public_session=public_session, options=options,
        ):
            if stream:
                yield "data:" + json.dumps({"code": 0, "message": "", "data": answer}, ensure_ascii=False) + "\n\n"
            else:
                yield answer
    except Exception as exc:
        if not stream:
            raise
        yield "data:" + json.dumps({"code": 500, "message": str(exc), "data": False}, ensure_ascii=False) + "\n\n"
    if stream:
        yield 'data:{"code":0,"message":"","data":true}\n\n'


async def async_completion(tenant_id, chat_id, question, name="New session", session_id=None, stream=True, **kwargs):
    assert name, "`name` can not be empty."
    dia = DialogService.query(id=chat_id, tenant_id=tenant_id, status=StatusEnum.VALID.value)
    assert dia, "You do not own the chat."

    target = hr_pi.is_target(dia[0])
    if target:
        access = kwargs.pop("_pi_access", None)
        if not isinstance(access, hr_pi.Access):
            access = hr_pi.Access.current()
        access = hr_pi.Access(access.allowed, access.headers, api_caller=True)
        owner = ConversationService.session_owner(tenant_id, access)
        if any(kb not in (dia[0].kb_ids or []) for kb in kwargs.pop("kb_ids", []) or []):
            raise ValueError("Datasets must belong to this assistant.")
    if not session_id:
        session_id = get_uuid()
        conv = {
            "id": session_id,
            "dialog_id": chat_id,
            "name": name,
            "message": [{"role": "assistant", "content": dia[0].prompt_config.get("prologue"), "created_at": time.time()}],
            "user_id": owner if target else kwargs.get("user_id", "")
        }
        ConversationService.save(**conv)
        if stream:
            yield "data:" + json.dumps({"code": 0, "message": "",
                                        "data": {
                                            "answer": conv["message"][0]["content"],
                                            "reference": {},
                                            "audio_binary": None,
                                            "id": None,
                                        "session_id": session_id
                                        }},
                                    ensure_ascii=False) + "\n\n"
            yield "data:" + json.dumps({"code": 0, "message": "", "data": True}, ensure_ascii=False) + "\n\n"
            return
        else:
            answer = {
                "answer": conv["message"][0]["content"],
                "reference": {},
                "audio_binary": None,
                "id": None,
                "session_id": session_id
            }
            yield answer
            return

    conv = ConversationService.query(id=session_id, dialog_id=chat_id)
    if not conv or getattr(conv[0], "storage_mode", None) == "rows":
        raise LookupError("Session does not exist")

    conv = conv[0]
    if target:
        if conv.user_id not in (owner, tenant_id):
            raise ValueError("Session does not belong to this caller.")
        async for answer in _target_completion(dia[0], conv, question, stream, access, kwargs):
            yield answer
        return
    msg = []
    question = stamp_user_message(
        {
            "content": question,
            "role": "user",
            "id": str(uuid4()),
        }
    )

    # Propagate runtime attachments so downstream chat flow can resolve file content.
    if isinstance(kwargs.get("files"), list) and kwargs["files"]:
        question["files"] = kwargs["files"]

    conv.message.append(question)
    for m in conv.message:
        if m["role"] == "system":
            continue
        if m["role"] == "assistant" and not msg:
            continue
        msg.append(m)
    message_id = msg[-1].get("id")
    e, dia = DialogService.get_by_id(conv.dialog_id)

    kb_ids = kwargs.get("kb_ids",[])
    dia.kb_ids = list(set(dia.kb_ids + kb_ids))
    if not conv.reference:
        conv.reference = []
    conv.message.append({"role": "assistant", "content": "", "id": message_id})
    conv.reference.append({"chunks": [], "doc_aggs": []})

    if stream:
        try:
            async for ans in async_chat(dia, msg, True, session_id=session_id, **kwargs):
                ans = structure_answer(conv, ans, message_id, session_id)
                yield "data:" + json.dumps({"code": 0, "data": ans}, ensure_ascii=False) + "\n\n"
            ConversationService.update_by_id(conv.id, conv.to_dict())
        except Exception as e:
            yield "data:" + json.dumps({"code": 500, "message": str(e),
                                        "data": {"answer": "**ERROR**: " + str(e), "reference": []}},
                                       ensure_ascii=False) + "\n\n"
        yield "data:" + json.dumps({"code": 0, "data": True}, ensure_ascii=False) + "\n\n"

    else:
        answer = None
        async for ans in async_chat(dia, msg, False, session_id=session_id, **kwargs):
            answer = structure_answer(conv, ans, message_id, session_id)
            ConversationService.update_by_id(conv.id, conv.to_dict())
            break
        yield answer

async def async_iframe_completion(dialog_id, question, session_id=None, stream=True, tenant_id=None, **kwargs):
    if tenant_id:
        exists, dia = DialogService.get_by_id(dialog_id)
        if (not exists
                or getattr(dia, "tenant_id", None) != tenant_id
                or str(getattr(dia, "status", "")) != StatusEnum.VALID.value):
            logger.warning(
                "Dialog lookup failed for tenant-scoped iframe completion: "
                "tenant_id=%s dialog_id=%s required_status=%s",
                tenant_id,
                dialog_id,
                StatusEnum.VALID.value,
            )
            raise AssertionError("Dialog not found")
    else:
        e, dia = DialogService.get_by_id(dialog_id)
        assert e, "Dialog not found"
    target = hr_pi.is_target(dia)
    public_session = kwargs.pop("_pi_embedded_token", None) or session_id
    if target:
        from common import settings
        if isinstance(public_session, str) and public_session.startswith("pi1."):
            session_id = hr_pi.embedded_session(settings.get_secret_key(), dia.tenant_id, dialog_id, public_session)
        else:
            session_id = None
    if not session_id:
        session_id = get_uuid()
        if target:
            public_session = hr_pi.embedded_token(settings.get_secret_key(), dia.tenant_id, dialog_id, session_id)
        else:
            public_session = session_id
        conv = {
            "id": session_id,
            "dialog_id": dialog_id,
            "user_id": dia.tenant_id if target else kwargs.get("user_id", ""),
            "message": [{"role": "assistant", "content": dia.prompt_config["prologue"], "created_at": time.time()}]
        }
        API4ConversationService.save(**conv)
        if target and not stream:
            yield {"answer": conv["message"][0]["content"], "reference": {}, "audio_binary": None, "id": None, "session_id": public_session}
            return
        yield "data:" + json.dumps({"code": 0, "message": "",
                                    "data": {
                                        "answer": conv["message"][0]["content"],
                                        "reference": {},
                                        "audio_binary": None,
                                        "id": None,
                                        "session_id": public_session
                                    }},
                                   ensure_ascii=False) + "\n\n"
        yield "data:" + json.dumps({"code": 0, "message": "", "data": True}, ensure_ascii=False) + "\n\n"
        return
    else:
        e, conv = API4ConversationService.get_by_id(session_id)
        assert e, "Session not found!"
        assert conv.dialog_id == dialog_id, "Session does not belong to this dialog"

    if target:
        if conv.user_id != dia.tenant_id:
            raise ValueError("Session does not belong to this caller.")
        access = kwargs.pop("_pi_access", None)
        if not isinstance(access, hr_pi.Access):
            access = hr_pi.Access.current()
        async for answer in _target_completion(dia, conv, question, stream, access, kwargs, public_session):
            yield answer
        return

    if not conv.message:
        conv.message = []
    messages = conv.message
    question = stamp_user_message(
        {
            "role": "user",
            "content": question,
            "id": str(uuid4()),
        }
    )
    messages.append(question)

    msg = []
    for m in messages:
        if m["role"] == "system":
            continue
        if m["role"] == "assistant" and not msg:
            continue
        msg.append(m)
    if not msg[-1].get("id"):
        msg[-1]["id"] = get_uuid()
    message_id = msg[-1]["id"]

    if not conv.reference:
        conv.reference = []
    conv.reference.append({"chunks": [], "doc_aggs": []})

    if stream:
        try:
            async for ans in async_chat(dia, msg, True, session_id=session_id, **kwargs):
                ans = structure_answer(conv, ans, message_id, public_session)
                yield "data:" + json.dumps({"code": 0, "message": "", "data": ans},
                                           ensure_ascii=False) + "\n\n"
            API4ConversationService.append_message(conv.id, conv.to_dict())
        except Exception as e:
            yield "data:" + json.dumps({"code": 500, "message": str(e),
                                        "data": {"answer": "**ERROR**: " + str(e), "reference": []}},
                                       ensure_ascii=False) + "\n\n"
        yield "data:" + json.dumps({"code": 0, "message": "", "data": True}, ensure_ascii=False) + "\n\n"

    else:
        answer = None
        async for ans in async_chat(dia, msg, False, session_id=session_id, **kwargs):
            answer = structure_answer(conv, ans, message_id, public_session)
            API4ConversationService.append_message(conv.id, conv.to_dict())
            break
        yield answer
