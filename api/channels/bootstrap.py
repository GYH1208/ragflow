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
"""Chat channel runtime, embedded in the RAGFlow API server.

Continuously reconciles the running channel bots against the ``chat_channel``
table: newly added bots are started, deleted ones are stopped, and edited ones
(credential/type change) are restarted — without restarting the server. Inbound
messages are answered with a RAG completion routed through the conversation
wired to that bot. Replaces the standalone ``server.py`` entrypoint.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from weakref import WeakValueDictionary

from api.channels.core.base import OutgoingFile, OutgoingImage

LOGGER = logging.getLogger(__name__)

_CITATION_PATTERN = re.compile(r"\[(?:ID:)?([0-9\u0660-\u0669\u06F0-\u06F9]+)\]")
_CITATION_DIGIT_TRANSLATION = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹",
    "01234567890123456789",
)
_HORIZONTAL_WHITESPACE = " \t"
_CITATION_TRAILING_PUNCTUATION = frozenset(",.;:!?，。；：！？、)]}）】")

# Channel packages bundled under api/channels that self-register on import.
_BUNDLED_CHANNELS = (
    "feishu",
    "discord",
    "telegram",
    "line",
    "wecom",
    "qqbot",
    "dingtalk",
    "whatsapp",
)

# How often (seconds) to reconcile running channels against the database.
_RECONCILE_INTERVAL_SECS = 10


def _trim_output_horizontal_suffix(parts: list[str]) -> None:
    while parts:
        trimmed = parts[-1].rstrip(_HORIZONTAL_WHITESPACE)
        if trimmed:
            parts[-1] = trimmed
            return
        parts.pop()


def _prepare_cited_output(
    answer: str,
    chunks: object,
    *,
    include_source_files: bool = False,
    allowed_dataset_ids: list[str] | None = None,
) -> tuple[str, list[OutgoingImage], list[OutgoingFile]]:
    text = answer or ""
    valid_chunks = chunks if isinstance(chunks, list) else []
    parts: list[str] = []
    images: list[OutgoingImage] = []
    files: list[OutgoingFile] = []
    seen_images: set[str] = set()
    seen_files: set[str] = set()
    allowed_datasets = {str(dataset_id) for dataset_id in (allowed_dataset_ids or []) if dataset_id}
    cursor = 0

    for match in _CITATION_PATTERN.finditer(text):
        segment = text[cursor : match.start()]
        if segment:
            parts.append(segment)
        cursor = match.end()

        index = int(match.group(1).translate(_CITATION_DIGIT_TRANSLATION))
        if index < len(valid_chunks) and isinstance(valid_chunks[index], dict):
            image_id = str(valid_chunks[index].get("image_id") or "")
            if image_id and image_id not in seen_images:
                seen_images.add(image_id)
                images.append(OutgoingImage(image_id=image_id))

            if include_source_files:
                document_id = str(valid_chunks[index].get("document_id") or "")
                filename = str(valid_chunks[index].get("document_name") or "")
                dataset_id = str(valid_chunks[index].get("dataset_id") or "")
                if document_id and filename and document_id not in seen_files and (not allowed_datasets or dataset_id in allowed_datasets):
                    seen_files.add(document_id)
                    files.append(OutgoingFile(document_id=document_id, filename=filename))

        space_end = cursor
        while space_end < len(text) and text[space_end] in _HORIZONTAL_WHITESPACE:
            space_end += 1

        next_char = text[space_end : space_end + 1]
        last_char = parts[-1][-1] if parts else ""
        if not next_char or next_char in "\r\n" or next_char in _CITATION_TRAILING_PUNCTUATION:
            _trim_output_horizontal_suffix(parts)
            cursor = space_end
        elif last_char in _HORIZONTAL_WHITESPACE or not last_char or last_char in "\r\n":
            cursor = space_end

    parts.append(text[cursor:])
    return "".join(parts), images, files


def _images_for_used_chunks(
    chunks: object,
    used_chunk_ids: list[str],
    max_images: int = 2,
    image_allowed: Callable[[dict], bool] | None = None,
) -> list[OutgoingImage]:
    valid_chunks = chunks if isinstance(chunks, list) else []
    chunks_by_id = {
        str(chunk.get("id")): chunk
        for chunk in valid_chunks
        if isinstance(chunk, dict) and chunk.get("id")
    }
    images: list[OutgoingImage] = []
    seen_image_ids: set[str] = set()
    for chunk_id in used_chunk_ids:
        chunk = chunks_by_id.get(str(chunk_id))
        if not chunk:
            continue
        image_id = str(chunk.get("image_id") or "")
        if not image_id or image_id in seen_image_ids:
            continue
        if image_allowed is not None and not image_allowed(chunk):
            continue
        seen_image_ids.add(image_id)
        images.append(OutgoingImage(image_id=image_id))
        if len(images) == max_images:
            break
    return images


def _register_channels() -> None:
    """Import each bundled channel package so it self-registers a builder.

    Each channel is imported independently: a missing optional dependency only
    disables that one channel instead of taking down the whole channel server.
    """
    for name in _BUNDLED_CHANNELS:
        try:
            importlib.import_module(f"api.channels.{name}")
        except Exception as ex:
            LOGGER.warning("chat channel '%s' unavailable: %s", name, ex)


def _fingerprint(channel: str, credential: dict) -> str:
    """Stable hash of the parts that require a channel restart when changed."""
    payload = json.dumps(
        {"channel": channel, "credential": credential},
        sort_keys=True,
        default=str,
    )
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


def _desired_channels() -> dict:
    """Return {chat_channel.id: (channel_type, credential, fingerprint)} for enabled bots."""
    from api.db.services.chat_channel_service import ChatChannelService

    desired: dict = {}
    for row in ChatChannelService.list_active():
        credential = (row.config or {}).get("credential", {}) or {}
        desired[row.id] = (row.channel, credential, _fingerprint(row.channel, credential))
    return desired


def _build_one(account_id: str, channel: str, credential: dict):
    """Build a single Channel instance, or None if the type has no builder."""
    from api.channels.core.registry import build_channels

    # account_id == chat_channel.id.
    instances = build_channels({"channels": {channel: {"accounts": {account_id: credential}}}})
    return instances[0] if instances else None


def _select_channel_history(
    messages: list[dict],
    *,
    refine_multiturn: bool,
    max_user_messages: int = 4,
) -> list[dict]:
    valid_messages = []
    for message in messages or []:
        if message.get("role") not in {"user", "assistant"}:
            continue
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        valid_messages.append(message)

    user_indexes = [
        index
        for index, message in enumerate(valid_messages)
        if message["role"] == "user"
    ]
    if not user_indexes:
        return []
    if not refine_multiturn:
        return [valid_messages[user_indexes[-1]]]

    selected_user_count = min(
        len(user_indexes),
        max(1, max_user_messages),
    )
    first_user_index = user_indexes[-selected_user_count]
    current_user_index = user_indexes[-1]
    return valid_messages[first_user_index : current_user_index + 1]


def _make_chat_handler(ch):
    """Build the inbound-message handler bound to a single channel.

    The message is appended to a per-end-user conversation under the dialog
    connected to the bot, a RAG completion is run against that dialog, and the
    answer is sent back. Streaming-capable channels receive cumulative answer
    updates; all other channels retain the one-shot response path. The
    connected dialog is resolved per message, so connection changes take
    effect immediately without restarting the channel. Channels with no
    connected dialog ignore inbound messages.
    """
    from api.channels.core.base import IncomingMessage, OutgoingMessage
    from api.db.services.chat_channel_service import ChatChannelService
    from api.db.services.conversation_service import ConversationService, structure_answer
    from api.db.services.dialog_service import DialogService, async_chat
    from api.db.services.evidence_service import EvidenceService
    from api.utils.chat_message_utils import stamp_user_message
    from common.misc_utils import get_uuid

    admission_locks = WeakValueDictionary()

    async def answer_claimed(msg, dia, conv, question, pi_enabled):
        from api.db.services import hr_pi_service

        attempt = question["id"]
        lock = admission_locks.setdefault((conv.id, msg.sender_id), asyncio.Lock())
        claim = None
        try:
            while True:
                async with lock:
                    # Cancelling the callback cannot stop a database transaction already running in a thread.
                    claim = asyncio.create_task(asyncio.to_thread(ConversationService.claim_channel_turn, conv.id, question, attempt))
                    status, messages, references = await asyncio.shield(claim)
                if status == "skip":
                    return
                if status == "run":
                    break
                await asyncio.sleep(0.25)

            history = _select_channel_history(
                hr_pi_service.actor_messages(messages, msg.sender_id),
                refine_multiturn=pi_enabled or bool((dia.prompt_config or {}).get("refine_multiturn")),
            )
            pi_history = hr_pi_service.PiHistory.from_conversation(history, references) if pi_enabled else None
            conv.message = list(history)
            conv.reference = [{"chunks": [], "doc_aggs": []}]
            async with asyncio.timeout(ConversationService.CHANNEL_CLAIM_SECONDS - 5):
                await answer(msg, dia, conv, history, messages[-1]["id"], attempt, True, pi_history)
        finally:
            if claim is not None:
                # A redelivery may own an older turn ID. Wait for its commit before releasing it.
                status, messages, _ = await claim
                if status in {"run", "wait"}:
                    await asyncio.to_thread(ConversationService.release_channel_turn, conv.id, messages[-1]["id"], attempt)

    async def handle(msg: IncomingMessage) -> None:
        if not (msg.text or "").strip():
            return

        # account_id == chat_channel.id; re-read so a re-connected dialog applies live.
        e, cc = ChatChannelService.get_by_id(ch.account_id)
        if not e or not cc.chat_id:
            LOGGER.info(
                "[%s:%s] no dialog connected; ignoring message",
                ch.channel_id,
                ch.account_id,
            )
            return

        e, dia = DialogService.get_by_id(cc.chat_id)
        if not e:
            LOGGER.warning("[%s:%s] connected dialog not found: %s", ch.channel_id, ch.account_id, cc.chat_id)
            return

        from api.db.services import hr_pi_service

        isolated = ch.channel_id == "wecom" and hr_pi_service.is_target(dia)
        pi_enabled = isolated and hr_pi_service.enabled(dia)
        if isolated and (
            cc.tenant_id != dia.tenant_id or msg.account_id != ch.account_id or not msg.sender_id
            or not msg.chat_id or (msg.chat_type == "group" and msg.chat_id == msg.sender_id)
        ):
            LOGGER.warning("[%s:%s] missing verified event identity or destination", ch.channel_id, ch.account_id)
            return
        private_hr = isolated and msg.chat_type == "p2p"
        conv = ConversationService.get_or_create_for_channel(cc.chat_id, ch.account_id, msg.chat_id, private_hr=private_hr)
        if conv is None:
            LOGGER.warning("[%s:%s] failed to get conversation for chat %s", ch.channel_id, ch.account_id, msg.chat_id)
            return
        if getattr(conv, "storage_mode", None) == "rows" and not private_hr:
            # Do not let a changed binding or chat type bypass sender isolation.
            LOGGER.warning("Ignoring channel event outside its private HR conversation scope")
            return

        message_id = get_uuid()
        question = stamp_user_message({"role": "user", "content": msg.text, "id": message_id})
        if isolated:
            question.update(sender_id=msg.sender_id, chat_type=msg.chat_type, business_id=msg.business_id or "arrival:" + message_id)
            await answer_claimed(msg, dia, conv, question, pi_enabled)
            return

        if not conv.message:
            conv.message = []
        conv.message.append(question)
        history = _select_channel_history(
            conv.message,
            refine_multiturn=bool((dia.prompt_config or {}).get("refine_multiturn")),
        )
        conv.reference = [r for r in (conv.reference or []) if r]
        conv.reference.append({"chunks": [], "doc_aggs": []})
        await answer(msg, dia, conv, history, message_id, message_id, False, None)

    async def answer(msg, dia, conv, history, message_id, attempt, isolated, pi_history):
        terminal_committed = False
        final_write_failed = False

        async def commit_final(text, reference):
            nonlocal terminal_committed, final_write_failed
            if not isolated:
                return True
            if terminal_committed:
                return False
            result = {"content": text, "created_at": time.time()}
            args = (conv.id, msg.sender_id, message_id, attempt, result)
            try:
                terminal_committed = await asyncio.to_thread(ConversationService.finish_channel_turn, *args, reference)
            except Exception:
                # Retry the same answer under the same claim. A rejected claim must never publish.
                final_write_failed = True
                if not reference:
                    raise
                LOGGER.warning("[%s:%s] retrying answer without references", ch.channel_id, ch.account_id, exc_info=True)
                terminal_committed = await asyncio.to_thread(ConversationService.finish_channel_turn, *args, {})
                final_write_failed = False
            return terminal_committed

        requested_image = None
        visible_answer = ""
        answer_text = ""
        answer_files = []
        raw_answer = ""
        reference = {}
        completion_succeeded = False
        stream_completed = False
        stream_started = False
        stream_id = ""
        text_send_result: bool | None = None
        try:
            send_source_files = bool(ch.supports_source_files and (dia.prompt_config or {}).get("send_source_file", False))
            chat_kwargs = {
                "quote": bool(ch.supports_reference_images or send_source_files),
                "_channel_send_source_files": send_source_files,
            }
            if isolated:
                chat_kwargs["session_id"] = conv.id
            if pi_history is not None:
                chat_kwargs["_pi_history"] = pi_history
            if (
                ch.channel_id == "wecom"
                and "deepseek-v4-flash"
                not in str(getattr(dia, "llm_id", "")).lower()
            ):
                chat_kwargs["_channel_disable_thinking"] = True
            if "{knowledge}" in (dia.prompt_config or {}).get("system", ""):
                chat_kwargs["knowledge"] = ""
            use_streaming = bool(ch.supports_streaming and msg.message_id)
            if use_streaming:
                stream_id = get_uuid()
                try:
                    await ch.send_stream(
                        OutgoingMessage(
                            chat_id=msg.chat_id,
                            text="正在查询知识库，请稍候…",
                            reply_to_message_id=msg.message_id,
                        ),
                        stream_id,
                        False,
                    )
                    stream_started = True
                except Exception as ex:
                    LOGGER.warning(
                        "[%s:%s] stream start failed; falling back to complete response: %s",
                        ch.channel_id,
                        ch.account_id,
                        ex,
                    )
                    use_streaming = False

            if use_streaming:
                thinking = False
                async for ans in async_chat(dia, history, True, **chat_kwargs):
                    structure_answer(conv, ans, message_id, conv.id)
                    if (ans or {}).get("start_to_think"):
                        thinking = True
                        continue
                    if (ans or {}).get("end_to_think"):
                        thinking = False
                        continue
                    if not (ans or {}).get("final"):
                        if thinking:
                            continue
                        visible_answer += (ans or {}).get("answer", "") or ""
                        prepared_partial = _prepare_cited_output(visible_answer, None)[0] if ch.hides_reference_markers else visible_answer
                        if prepared_partial:
                            await ch.send_stream(
                                OutgoingMessage(
                                    chat_id=msg.chat_id,
                                    text=prepared_partial,
                                    reply_to_message_id=msg.message_id,
                                ),
                                stream_id,
                                False,
                            )
                        continue

                    raw_answer = (ans or {}).get("answer", "") or visible_answer
                    reference = (ans or {}).get("reference") or {}
                    requested_image = ans.get("_pi_requested_image") or reference.get("pi_image")
                    prepared_text, _, cited_files = _prepare_cited_output(
                        raw_answer,
                        reference.get("chunks"),
                        include_source_files=send_source_files,
                        allowed_dataset_ids=dia.kb_ids,
                    )
                    answer_text = prepared_text if ch.hides_reference_markers else raw_answer
                    answer_files = cited_files if send_source_files else []
                    if not answer_text:
                        answer_text = "未生成有效回答。"
                    if not await commit_final(raw_answer or answer_text, reference):
                        return
                    text_send_result = await ch.send_stream(
                        OutgoingMessage(
                            chat_id=msg.chat_id,
                            text=answer_text,
                            reply_to_message_id=msg.message_id,
                            images=[],
                            files=answer_files,
                        ),
                        stream_id,
                        True,
                    )
                    stream_completed = True
                    completion_succeeded = True
                    break
                if not stream_completed:
                    raw_answer = visible_answer
                    reference = {}
                    answer_text = _prepare_cited_output(visible_answer, None)[0] if ch.hides_reference_markers else visible_answer
                    if not answer_text:
                        answer_text = "未生成有效回答。"
                    if not await commit_final(raw_answer or answer_text, reference):
                        return
                    text_send_result = await ch.send_stream(
                        OutgoingMessage(
                            chat_id=msg.chat_id,
                            text=answer_text,
                            reply_to_message_id=msg.message_id,
                            images=[],
                        ),
                        stream_id,
                        True,
                    )
                    stream_completed = True
                    completion_succeeded = True
                if not isolated:
                    ConversationService.update_by_id(conv.id, conv.to_dict())
            else:
                async for ans in async_chat(dia, history, False, **chat_kwargs):
                    structure_answer(conv, ans, message_id, conv.id)
                    raw_answer = (ans or {}).get("answer", "") or ""
                    reference = (ans or {}).get("reference") or {}
                    requested_image = ans.get("_pi_requested_image") or reference.get("pi_image")
                    prepared_text, _, cited_files = _prepare_cited_output(
                        raw_answer,
                        reference.get("chunks"),
                        include_source_files=send_source_files,
                        allowed_dataset_ids=dia.kb_ids,
                    )
                    answer_text = prepared_text if ch.hides_reference_markers else raw_answer
                    answer_files = cited_files if send_source_files else []
                    if isolated:
                        if not await commit_final(raw_answer, reference):
                            return
                    else:
                        ConversationService.update_by_id(conv.id, conv.to_dict())
                    completion_succeeded = True
                    break
        except Exception as ex:
            LOGGER.exception("[%s:%s] completion failed", ch.channel_id, ch.account_id)
            if terminal_committed:
                return
            if final_write_failed:
                # Both writes failed. Only close an existing stream with text already shown.
                if not stream_started or not visible_answer:
                    return
                answer_text = _prepare_cited_output(visible_answer, None)[0] if ch.hides_reference_markers else visible_answer
                if not answer_text:
                    return
            else:
                answer_text = "本次问答未完成，请重新提问。" if isolated else f"**ERROR**: {ex}"
                if not await commit_final(answer_text, {}):
                    return
            if stream_started:
                try:
                    text_send_result = await ch.send_stream(
                        OutgoingMessage(
                            chat_id=msg.chat_id,
                            text=answer_text,
                            reply_to_message_id=msg.message_id,
                            images=[],
                        ),
                        stream_id,
                        True,
                    )
                    stream_completed = True
                except Exception:
                    if isolated:
                        return
                    LOGGER.exception(
                        "[%s:%s] failed to finish errored stream",
                        ch.channel_id,
                        ch.account_id,
                    )

        if answer_text and not stream_completed:
            text_send_result = await ch.send(
                OutgoingMessage(
                    chat_id=msg.chat_id,
                    text=answer_text,
                    reply_to_message_id=msg.message_id or None,
                    images=[],
                    files=answer_files,
                )
            )

        if not answer_text or not completion_succeeded:
            return

        valid_chunks = (
            reference.get("chunks", [])
            if isinstance(reference, dict)
            else []
        )
        has_image_candidate = any(
            isinstance(chunk, dict) and chunk.get("image_id")
            for chunk in valid_chunks
        )
        quote_enabled = bool(
            (dia.prompt_config or {}).get("quote", True)
        )
        dialog_allows_pdf_images = (
            (dia.prompt_config or {}).get("send_pdf_reference_images") is True
        )
        if not ch.supports_reference_images:
            LOGGER.info(
                "[%s:%s] evidence skipped reason=unsupported_channel",
                ch.channel_id,
                ch.account_id,
            )
            return
        if not quote_enabled:
            LOGGER.info(
                "[%s:%s] evidence skipped reason=quote_disabled",
                ch.channel_id,
                ch.account_id,
            )
            return
        if text_send_result is not True:
            LOGGER.info(
                "[%s:%s] evidence skipped reason=text_send_unconfirmed",
                ch.channel_id,
                ch.account_id,
            )
            return
        if not has_image_candidate:
            LOGGER.info(
                "[%s:%s] evidence skipped reason=no_image_candidates",
                ch.channel_id,
                ch.account_id,
            )
            return

        try:
            if pi_history is not None and requested_image is not None:
                if requested_image is True and len(valid_chunks) == 1:
                    requested_image = valid_chunks[0].get("id")
                valid_chunks = [
                    chunk for chunk in valid_chunks
                    if isinstance(chunk, dict) and chunk.get("id") == requested_image
                    and chunk.get("dataset_id") in dia.kb_ids and chunk.get("document_id") and chunk.get("image_id")
                ]
                if len(valid_chunks) != 1:
                    return
                from rag.utils.base64_image import parse_storage_composite_id

                selected = valid_chunks[0]
                storage = parse_storage_composite_id(selected["image_id"])
                if not storage or storage[0] not in {selected["dataset_id"], "imagetemps"}:
                    return
                used_chunk_ids = [requested_image]
                status, duration_ms = "requested", 0.0
            else:
                resolution = await EvidenceService.resolve_for_dialog(dia, msg.text, raw_answer, valid_chunks)
                if resolution.status == "error":
                    LOGGER.info(
                        "[%s:%s] evidence skipped reason=resolution_error",
                        ch.channel_id,
                        ch.account_id,
                    )
                    return
                used_chunk_ids = resolution.used_chunk_ids
                status, duration_ms = resolution.status, resolution.duration_ms

            saved = ConversationService.update_reference_evidence(
                conv.id,
                message_id,
                used_chunk_ids,
            )
            if not saved:
                LOGGER.warning(
                    "[%s:%s] evidence persistence failed "
                    "conversation_id=%s message_id=%s",
                    ch.channel_id,
                    ch.account_id,
                    conv.id,
                    message_id,
                )

            evidence_images = _images_for_used_chunks(
                valid_chunks,
                used_chunk_ids,
                image_allowed=lambda chunk: ch.allows_reference_image(
                    chunk,
                    dialog_allows_pdf_images=dialog_allows_pdf_images,
                ),
            )
            LOGGER.info(
                "[%s:%s] evidence delivery conversation_id=%s "
                "message_id=%s status=%s used_chunk_ids=%s "
                "image_ids=%s duration_ms=%.1f",
                ch.channel_id,
                ch.account_id,
                conv.id,
                message_id,
                status,
                used_chunk_ids,
                [image.image_id for image in evidence_images],
                duration_ms,
            )
            if not evidence_images:
                LOGGER.info(
                    "[%s:%s] evidence skipped reason=no_trusted_evidence",
                    ch.channel_id,
                    ch.account_id,
                )
                return
            await ch.send(OutgoingMessage(
                chat_id=msg.chat_id,
                text="",
                reply_to_message_id=msg.message_id if isolated else None,
                images=evidence_images,
            ))
        except Exception:
            LOGGER.exception(
                "[%s:%s] evidence delivery failed",
                ch.channel_id,
                ch.account_id,
            )

    return handle


async def _stop_channel(running: dict, account_id: str, *, shutdown: bool = False) -> None:
    entry = running.pop(account_id, None)
    if not entry:
        return
    ch = entry["ch"]
    try:
        if shutdown and ch.channel_id == "wecom":
            await ch.stop(drain_timeout=20)
        else:
            await ch.stop()
        LOGGER.info("stopped chat channel %s:%s", ch.channel_id, account_id)
    except Exception as ex:
        LOGGER.error("failed to stop chat channel %s: %s", account_id, ex)


async def _start_channel(running: dict, account_id: str, channel: str, credential: dict, fp: str) -> bool:
    """Build, wire and start one channel. Returns True on success.

    Any failure (e.g. invalid credentials) is contained here so a single bad bot
    config never aborts the reconcile pass for the other channels.
    """
    try:
        ch = _build_one(account_id, channel, credential)
    except Exception as ex:
        LOGGER.error(
            "failed to build chat channel %s (%s); check its credentials: %s",
            account_id,
            channel,
            ex,
        )
        return False
    if ch is None:
        return False

    ch.set_message_handler(_make_chat_handler(ch))
    try:
        await ch.start()
    except Exception as ex:
        LOGGER.error("failed to start chat channel %s (%s): %s", account_id, channel, ex)
        return False

    running[account_id] = {"ch": ch, "fp": fp}
    LOGGER.info("started chat channel %s:%s", ch.channel_id, account_id)
    return True


async def _reconcile(running: dict, failed: dict) -> None:
    """Diff desired (DB) vs running channels and apply start/stop/restart.

    ``failed`` remembers configs that could not be started so they are not
    retried (and re-logged) every tick until their credentials change.
    """
    desired = await asyncio.to_thread(_desired_channels)

    # Stop channels that were removed or whose credentials/type changed.
    for account_id in list(running.keys()):
        changed = account_id in desired and desired[account_id][2] != running[account_id]["fp"]
        if account_id not in desired or changed:
            await _stop_channel(running, account_id)

    # Drop remembered failures that are gone or whose config changed, so an
    # edited (hopefully fixed) bot is retried.
    for account_id in list(failed.keys()):
        if account_id not in desired or desired[account_id][2] != failed[account_id]:
            failed.pop(account_id, None)

    active_whatsapp = any(channel == "whatsapp" for channel, _, _ in desired.values())
    if not active_whatsapp:
        active_whatsapp = any(entry["ch"].channel_id == "whatsapp" for entry in running.values())
    from api.channels.whatsapp.gateway import sync_whatsapp_gateway

    try:
        await sync_whatsapp_gateway(active_whatsapp)
    except Exception:
        LOGGER.exception("failed to sync WhatsApp gateway enabled=%s", active_whatsapp)

    # Start channels that are new (skip ones already known to fail with this config).
    for account_id, (channel, credential, fp) in desired.items():
        if account_id in running or failed.get(account_id) == fp:
            continue
        if not await _start_channel(running, account_id, channel, credential, fp):
            failed[account_id] = fp


async def run_channels(stop_event: threading.Event) -> None:
    """Reconcile and run channels until ``stop_event`` is set."""
    _register_channels()

    running: dict = {}
    failed: dict = {}
    try:
        while not stop_event.is_set():
            try:
                await _reconcile(running, failed)
            except Exception as ex:
                LOGGER.error("chat channel reconcile failed: %s", ex)

            for _ in range(_RECONCILE_INTERVAL_SECS):
                if stop_event.is_set():
                    break
                await asyncio.sleep(1)
    finally:
        LOGGER.info("Stopping chat channels...")
        await asyncio.gather(*(_stop_channel(running, account_id, shutdown=True) for account_id in list(running)))


def start_channel_server(stop_event: threading.Event) -> None:
    """Thread entrypoint: run the channel event loop, isolating any failure."""
    try:
        asyncio.run(run_channels(stop_event))
    except Exception as ex:
        LOGGER.exception("Chat channel server crashed: %s", ex)
