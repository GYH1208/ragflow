import asyncio
import base64
import hashlib
import json
import logging
import threading
from unittest.mock import AsyncMock, call

import pytest

from api.channels import bootstrap
from api.channels.core.base import OutgoingFile, OutgoingImage, OutgoingMessage
from api.channels.wecom.channel import WeComAccount, WeComChannel, _build


def make_channel(*, send_pdf_reference_images: bool = False):
    channel = WeComChannel(
        WeComAccount(
            account_id="acc",
            connection_type="websocket",
            bot_id="bot",
            secret="secret",
            send_pdf_reference_images=send_pdf_reference_images,
        )
    )
    channel._ws = AsyncMock()
    channel._ws.closed = False
    channel._ws_send_lock = asyncio.Lock()
    return channel


def test_wecom_hides_reference_markers():
    assert make_channel().hides_reference_markers is True
    assert make_channel().supports_source_files is True


@pytest.mark.parametrize(
    ("channel_enabled", "dialog_enabled", "expected"),
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, True, True),
    ],
)
def test_wecom_pdf_reference_images_require_both_switches(
    channel_enabled,
    dialog_enabled,
    expected,
):
    channel = make_channel(send_pdf_reference_images=channel_enabled)

    assert channel.allows_reference_image(
        {
            "image_id": "pdf-image",
            "document_name": " policy.PdF ",
        },
        dialog_allows_pdf_images=dialog_enabled,
    ) is expected


@pytest.mark.parametrize(
    ("channel_enabled", "dialog_enabled", "expected"),
    [(False, True, False), (True, False, False), (True, True, True)],
)
def test_wecom_pdf_reference_images_from_legacy_filename_follow_both_switches(
    channel_enabled,
    dialog_enabled,
    expected,
):
    channel = make_channel(send_pdf_reference_images=channel_enabled)

    assert channel.allows_reference_image(
        {
            "image_id": "pdf-image",
            "docnm_kwd": "policy.pdf",
        },
        dialog_allows_pdf_images=dialog_enabled,
    ) is expected


@pytest.mark.parametrize("dialog_enabled", [False, True])
def test_wecom_allows_non_pdf_reference_images_regardless_of_switches(dialog_enabled):
    assert make_channel().allows_reference_image(
        {
            "image_id": "answer-image",
            "document_name": "faq.docx",
        },
        dialog_allows_pdf_images=dialog_enabled,
    ) is True


def test_wecom_rejects_reference_images_without_source_filename(caplog):
    channel = make_channel()

    with caplog.at_level(logging.WARNING, logger="api.channels.wecom.channel"):
        allowed = channel.allows_reference_image({"image_id": "unknown-image"})

    assert allowed is False
    assert "reason=missing_document_name" in caplog.text


def test_wecom_logs_channel_level_pdf_rejection(caplog):
    channel = make_channel(send_pdf_reference_images=False)

    with caplog.at_level(logging.INFO, logger="api.channels.wecom.channel"):
        allowed = channel.allows_reference_image(
            {"image_id": "pdf-image", "document_name": "policy.pdf"},
            dialog_allows_pdf_images=True,
        )

    assert allowed is False
    assert "reason=channel_pdf_images_disabled" in caplog.text


def test_wecom_logs_dialog_level_pdf_rejection(caplog):
    channel = make_channel(send_pdf_reference_images=True)

    with caplog.at_level(logging.INFO, logger="api.channels.wecom.channel"):
        allowed = channel.allows_reference_image(
            {"image_id": "pdf-image", "document_name": "policy.pdf"},
            dialog_allows_pdf_images=False,
        )

    assert allowed is False
    assert "reason=dialog_pdf_images_disabled" in caplog.text


def test_wecom_builder_defaults_pdf_reference_images_to_disabled():
    channel = _build(
        "acc",
        {
            "connection_type": "websocket",
            "bot_id": "bot",
            "secret": "secret",
        },
    )

    assert channel.account.send_pdf_reference_images is False


def test_wecom_builder_reads_enabled_pdf_reference_image_setting():
    channel = _build(
        "acc",
        {
            "connection_type": "websocket",
            "bot_id": "bot",
            "secret": "secret",
            "send_pdf_reference_images": True,
        },
    )

    assert channel.account.send_pdf_reference_images is True


def test_wecom_builder_does_not_enable_pdf_images_for_string_values():
    channel = _build(
        "acc",
        {
            "connection_type": "websocket",
            "bot_id": "bot",
            "secret": "secret",
            "send_pdf_reference_images": "true",
        },
    )

    assert channel.account.send_pdf_reference_images is False


@pytest.mark.asyncio
async def test_websocket_text_send_returns_true_after_ack(monkeypatch):
    channel = make_channel()
    monkeypatch.setattr(
        channel,
        "_ws_request",
        AsyncMock(return_value={"body": {}}),
    )

    result = await channel.send(
        OutgoingMessage(chat_id="chat-1", text="answer")
    )

    assert result is True


@pytest.mark.asyncio
async def test_websocket_text_send_returns_false_when_ack_fails(monkeypatch):
    channel = make_channel()
    monkeypatch.setattr(
        channel,
        "_ws_request",
        AsyncMock(side_effect=RuntimeError("send failed")),
    )

    result = await channel.send(
        OutgoingMessage(chat_id="chat-1", text="answer")
    )

    assert result is False


@pytest.mark.asyncio
async def test_websocket_media_only_message_sends_all_images(monkeypatch):
    channel = make_channel()
    request = AsyncMock(return_value={"body": {}})
    send_image = AsyncMock()
    monkeypatch.setattr(channel, "_ws_request", request)
    monkeypatch.setattr(
        channel,
        "_load_stored_image",
        lambda image_id: image_id.encode(),
    )
    monkeypatch.setattr(
        channel,
        "_upload_websocket_image",
        AsyncMock(side_effect=["media-a", "media-b"]),
    )
    monkeypatch.setattr(channel, "_send_websocket_image", send_image)

    result = await channel.send(OutgoingMessage(
        chat_id="chat-1",
        text="",
        images=[OutgoingImage("image-a"), OutgoingImage("image-b")],
    ))

    request.assert_not_awaited()
    assert send_image.await_args_list == [
        call("chat-1", "media-a"),
        call("chat-1", "media-b"),
    ]
    assert result is True


@pytest.mark.asyncio
async def test_ws_request_resolves_matching_response():
    channel = make_channel()
    task = asyncio.create_task(channel._ws_request("aibot_send_msg", {"chatid": "chat"}))
    await asyncio.sleep(0)
    sent = channel._ws.send_json.await_args.args[0]
    response = {
        "cmd": "aibot_send_msg",
        "headers": sent["headers"],
        "errcode": 0,
        "body": {"ok": True},
    }
    await channel._handle_ws_payload(json.dumps(response))

    assert await task == response


@pytest.mark.asyncio
async def test_ws_request_reuses_explicit_request_id():
    channel = make_channel()
    task = asyncio.create_task(
        channel._ws_request(
            "aibot_respond_msg",
            {"msgtype": "stream"},
            request_id="callback-1",
        )
    )
    await asyncio.sleep(0)
    sent = channel._ws.send_json.await_args.args[0]

    assert sent["headers"] == {"req_id": "callback-1"}

    response = {
        "cmd": "aibot_respond_msg",
        "headers": {"req_id": "callback-1"},
        "errcode": 0,
        "body": {},
    }
    await channel._handle_ws_payload(json.dumps(response))
    assert await task == response


@pytest.mark.asyncio
async def test_websocket_stream_reply_reuses_callback_request_and_stream_ids(monkeypatch):
    channel = make_channel()
    request = AsyncMock(return_value={"body": {}})
    monkeypatch.setattr(channel, "_ws_request", request)

    await channel.send_stream(
        OutgoingMessage(
            chat_id="chat-1",
            text="完整正文",
            reply_to_message_id="callback-1",
        ),
        stream_id="stream-1",
        finish=False,
    )

    request.assert_awaited_once_with(
        "aibot_respond_msg",
        {
            "msgtype": "stream",
            "stream": {
                "id": "stream-1",
                "content": "完整正文",
                "finish": False,
            },
        },
        request_id="callback-1",
    )


@pytest.mark.asyncio
async def test_websocket_stream_sends_attachments_only_after_final_frame(monkeypatch):
    channel = make_channel()
    request = AsyncMock(return_value={"body": {}})
    attachments = AsyncMock()
    monkeypatch.setattr(channel, "_ws_request", request)
    monkeypatch.setattr(channel, "_send_websocket_attachments", attachments)
    message = OutgoingMessage(
        chat_id="chat-1",
        text="完整正文",
        reply_to_message_id="callback-1",
        images=[OutgoingImage("image-1")],
    )

    await channel.send_stream(message, stream_id="stream-1", finish=False)
    attachments.assert_not_awaited()

    final_result = await channel.send_stream(
        message,
        stream_id="stream-1",
        finish=True,
    )
    attachments.assert_awaited_once_with(message)
    assert final_result is True


@pytest.mark.asyncio
async def test_ws_request_raises_for_protocol_error():
    channel = make_channel()
    task = asyncio.create_task(channel._ws_request("aibot_send_msg", {}))
    await asyncio.sleep(0)
    sent = channel._ws.send_json.await_args.args[0]
    await channel._handle_ws_payload(
        json.dumps(
            {
                "headers": sent["headers"],
                "errcode": 40001,
                "errmsg": "bad request",
            }
        )
    )

    with pytest.raises(RuntimeError, match="40001"):
        await task


@pytest.mark.asyncio
async def test_ws_request_rejects_ack_without_errcode():
    channel = make_channel()
    task = asyncio.create_task(channel._ws_request("aibot_send_msg", {}))
    await asyncio.sleep(0)
    sent = channel._ws.send_json.await_args.args[0]

    await channel._handle_ws_payload(json.dumps({"headers": sent["headers"]}))

    with pytest.raises(RuntimeError, match="errcode"):
        await task


@pytest.mark.asyncio
async def test_ws_request_rejects_non_numeric_errcode():
    channel = make_channel()
    task = asyncio.create_task(channel._ws_request("aibot_send_msg", {}))
    await asyncio.sleep(0)
    sent = channel._ws.send_json.await_args.args[0]

    await channel._handle_ws_payload(json.dumps({"headers": sent["headers"], "errcode": "invalid"}))

    with pytest.raises(RuntimeError, match="errcode"):
        await task


@pytest.mark.asyncio
async def test_ws_payload_ignores_non_object_json():
    channel = make_channel()
    await channel._handle_ws_payload(json.dumps([]))


@pytest.mark.asyncio
async def test_disconnect_fails_and_clears_pending_requests():
    channel = make_channel()
    task = asyncio.create_task(channel._ws_request("aibot_send_msg", {}))
    await asyncio.sleep(0)

    channel._fail_pending_requests(ConnectionError("disconnected"))

    with pytest.raises(ConnectionError, match="disconnected"):
        await task
    assert channel._ws_pending == {}


@pytest.mark.asyncio
async def test_server_shutdown_keeps_wecom_open_until_the_final_reply_is_acknowledged(monkeypatch, caplog):
    channel = make_channel()
    stop_event = threading.Event()
    started = asyncio.Event()
    finish = asyncio.Event()
    events = []

    async def handle(message):
        started.set()
        await finish.wait()
        reply = OutgoingMessage(message.chat_id, "private answer", reply_to_message_id=message.message_id)
        await channel.send_stream(reply, "stream", True)
        events.append("acknowledged")

    async def acknowledge(payload):
        ack = {"cmd": "aibot_respond_msg", "headers": payload["headers"], "errcode": 0}
        await channel._handle_ws_payload(json.dumps(ack))

    async def reconcile(running, failed):
        running["acc"] = {"ch": channel}
        await channel._handle_ws_payload(json.dumps({
            "cmd": "aibot_msg_callback",
            "headers": {"req_id": "callback-1"},
            "body": {"from": {"userid": "employee"}, "msgtype": "text", "text": {"content": "private question"}},
        }))
        await started.wait()
        stop_event.set()
        asyncio.get_running_loop().call_soon(finish.set)

    channel.set_message_handler(handle)
    channel._ws.send_json.side_effect = acknowledge
    channel._ws.close.side_effect = lambda: events.append("closed")
    monkeypatch.setattr(bootstrap, "_register_channels", lambda: None)
    monkeypatch.setattr(bootstrap, "_reconcile", reconcile)
    with caplog.at_level(logging.INFO, logger="api.channels.wecom.channel"):
        await asyncio.wait_for(bootstrap.run_channels(stop_event), 1)
    assert events == ["acknowledged", "closed"]
    assert "final text acknowledged req_id=callback-1" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.asyncio
async def test_shutdown_cancels_a_stuck_wecom_callback_after_the_grace_period(caplog):
    channel = make_channel()
    ws = channel._ws
    blocked = asyncio.Event()
    channel._schedule_ws_callback(blocked.wait())
    (task,) = channel._ws_callback_tasks
    with caplog.at_level(logging.WARNING, logger="api.channels.wecom.channel"):
        await asyncio.wait_for(channel.stop(drain_timeout=0.02), 1)
    assert task.cancelled() and not channel._ws_callback_tasks
    assert "shutdown interrupted 1 callbacks" in caplog.text
    ws.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_final_reply_is_logged_as_unconfirmed_without_text_or_retry(caplog):
    channel = make_channel()
    channel._ws.send_json.side_effect = ConnectionError("offline")
    reply = OutgoingMessage("chat", "private answer", reply_to_message_id="callback-2")
    with caplog.at_level(logging.INFO, logger="api.channels.wecom.channel"), pytest.raises(ConnectionError):
        await channel.send_stream(reply, "stream", True)
    assert channel._ws.send_json.await_count == 1
    assert "final text unconfirmed req_id=callback-2" in caplog.text
    assert "acknowledged" not in caplog.text and "private" not in caplog.text


@pytest.mark.asyncio
async def test_message_callback_does_not_block_ack_processing():
    channel = make_channel()
    handler_done = asyncio.Event()

    async def handler(message):
        await channel.send(OutgoingMessage(chat_id=message.chat_id, text="answer"))
        handler_done.set()

    channel.set_message_handler(handler)
    callback = {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": "callback-1"},
        "body": {
            "msgtype": "text",
            "from": {"userid": "user-1"},
            "chatid": "chat-1",
            "chattype": "group",
            "text": {"content": "question"},
        },
    }

    await asyncio.wait_for(channel._handle_ws_payload(json.dumps(callback)), 0.1)
    for _ in range(10):
        if channel._ws.send_json.await_count:
            break
        await asyncio.sleep(0)
    sent = channel._ws.send_json.await_args.args[0]
    await channel._handle_ws_payload(
        json.dumps(
            {
                "cmd": "aibot_send_msg",
                "headers": sent["headers"],
                "errcode": 0,
            }
        )
    )

    await asyncio.wait_for(handler_done.wait(), 0.1)


@pytest.mark.asyncio
async def test_websocket_voice_message_dispatches_wecom_transcript():
    channel = make_channel()
    received = []

    async def handler(message):
        received.append(message)

    channel.set_message_handler(handler)
    raw = {"cmd": "aibot_msg_callback"}

    await channel._handle_ws_message(
        {"req_id": "voice-request-1"},
        {
            "msgtype": "voice",
            "msgid": "voice-event-1",
            "from": {"userid": "user-1"},
            "chatid": "chat-1",
            "chattype": "group",
            "voice": {"content": "我的年假有多少天"},
        },
        raw,
    )

    assert len(received) == 1
    assert received[0].text == "我的年假有多少天"
    assert received[0].sender_id == "user-1"
    assert received[0].chat_id == "chat-1"
    assert received[0].chat_type == "group"
    assert received[0].message_id == "voice-request-1"
    assert received[0].business_id == "voice-event-1"
    assert received[0].raw is raw


@pytest.mark.asyncio
async def test_websocket_message_logs_sender_identifiers_without_content(caplog):
    channel = make_channel()

    with caplog.at_level(logging.INFO, logger="api.channels.wecom.channel"):
        await channel._handle_ws_message(
            {"req_id": "request-1"},
            {
                "msgtype": "text",
                "from": {"userid": "user-1"},
                "chatid": "chat-1",
                "chattype": "group",
                "text": {"content": "private question"},
            },
            {},
        )

    assert ("[wecom:acc] inbound message user_id=user-1 chat_id=chat-1 chat_type=group req_id=request-1") in caplog.messages
    assert "private question" not in caplog.text


@pytest.mark.asyncio
async def test_upload_image_uses_init_chunks_and_finish(monkeypatch):
    channel = make_channel()
    requests = []

    async def request(cmd, body):
        requests.append((cmd, body))
        if cmd == "aibot_upload_media_init":
            return {"body": {"upload_id": "upload-1"}}
        if cmd == "aibot_upload_media_finish":
            return {"body": {"media_id": "media-1"}}
        return {"body": {}}

    monkeypatch.setattr(channel, "_ws_request", request)
    monkeypatch.setattr("api.channels.wecom.channel.WECOM_MEDIA_CHUNK_SIZE", 3)

    assert await channel._upload_websocket_image(b"abcdefg", "reference.jpg") == "media-1"
    assert requests[0] == (
        "aibot_upload_media_init",
        {
            "type": "image",
            "filename": "reference.jpg",
            "total_size": 7,
            "total_chunks": 3,
            "md5": hashlib.md5(b"abcdefg").hexdigest(),
        },
    )
    assert [request[1]["chunk_index"] for request in requests[1:4]] == [0, 1, 2]
    assert base64.b64decode(requests[1][1]["base64_data"]) == b"abc"
    assert requests[-1] == (
        "aibot_upload_media_finish",
        {"upload_id": "upload-1"},
    )


@pytest.mark.asyncio
async def test_upload_file_uses_file_media_type(monkeypatch):
    channel = make_channel()
    requests = []

    async def request(cmd, body):
        requests.append((cmd, body))
        if cmd == "aibot_upload_media_init":
            return {"body": {"upload_id": "upload-1"}}
        if cmd == "aibot_upload_media_finish":
            return {"body": {"media_id": "media-1"}}
        return {"body": {}}

    monkeypatch.setattr(channel, "_ws_request", request)

    assert await channel._upload_websocket_media(b"document", "guide.docx", "file") == "media-1"
    assert requests[0][1]["type"] == "file"
    assert requests[0][1]["filename"] == "guide.docx"


@pytest.mark.asyncio
async def test_upload_image_requires_media_id(monkeypatch):
    channel = make_channel()

    async def request(cmd, body):
        if cmd == "aibot_upload_media_init":
            return {"body": {"upload_id": "upload-1"}}
        return {"body": {}}

    monkeypatch.setattr(channel, "_ws_request", request)

    with pytest.raises(RuntimeError, match="media_id"):
        await channel._upload_websocket_image(b"image", "reference.jpg")


@pytest.mark.asyncio
async def test_upload_image_rejects_more_than_100_chunks(monkeypatch):
    channel = make_channel()

    async def request(cmd, body):
        if cmd == "aibot_upload_media_init":
            return {"body": {"upload_id": "upload-1"}}
        if cmd == "aibot_upload_media_finish":
            return {"body": {"media_id": "media-1"}}
        return {"body": {}}

    monkeypatch.setattr(channel, "_ws_request", request)
    monkeypatch.setattr("api.channels.wecom.channel.WECOM_MEDIA_CHUNK_SIZE", 1)

    with pytest.raises(ValueError, match="100"):
        await channel._upload_websocket_image(b"x" * 101, "reference.jpg")


@pytest.mark.asyncio
async def test_send_websocket_image_uses_media_id(monkeypatch):
    channel = make_channel()
    request = AsyncMock(return_value={"body": {}})
    monkeypatch.setattr(channel, "_ws_request", request)

    await channel._send_websocket_image("chat-1", "media-1")

    request.assert_awaited_once_with(
        "aibot_send_msg",
        {
            "chatid": "chat-1",
            "msgtype": "image",
            "image": {"media_id": "media-1"},
        },
    )


@pytest.mark.asyncio
async def test_send_websocket_file_uses_media_id(monkeypatch):
    channel = make_channel()
    request = AsyncMock(return_value={"body": {}})
    monkeypatch.setattr(channel, "_ws_request", request)

    await channel._send_websocket_media("chat-1", "media-1", "file")

    request.assert_awaited_once_with(
        "aibot_send_msg",
        {
            "chatid": "chat-1",
            "msgtype": "file",
            "file": {"media_id": "media-1"},
        },
    )


@pytest.mark.asyncio
async def test_websocket_sends_text_then_images_in_order(monkeypatch):
    channel = make_channel()
    events = []

    async def request(cmd, body):
        events.append((cmd, body))
        return {"body": {}}

    async def send_image(chat_id, media_id):
        events.append(("image", media_id))

    monkeypatch.setattr(channel, "_ws_request", request)
    monkeypatch.setattr(channel, "_load_stored_image", lambda image_id: image_id.encode())
    monkeypatch.setattr(
        channel,
        "_upload_websocket_image",
        AsyncMock(side_effect=["media-a", "media-b"]),
    )
    monkeypatch.setattr(channel, "_send_websocket_image", send_image)

    await channel.send(
        OutgoingMessage(
            chat_id="chat-1",
            text="answer",
            images=[OutgoingImage("image-a"), OutgoingImage("image-b")],
        )
    )

    assert events[0][1]["msgtype"] == "markdown"
    assert events[1:] == [("image", "media-a"), ("image", "media-b")]


@pytest.mark.asyncio
async def test_image_failure_does_not_block_later_images(
    monkeypatch,
    caplog,
):
    channel = make_channel()
    request = AsyncMock(return_value={"body": {}})
    monkeypatch.setattr(channel, "_ws_request", request)
    monkeypatch.setattr(channel, "_load_stored_image", lambda image_id: image_id.encode())
    monkeypatch.setattr(
        channel,
        "_upload_websocket_image",
        AsyncMock(side_effect=[RuntimeError("failed"), "media-b"]),
    )
    send_image = AsyncMock()
    monkeypatch.setattr(channel, "_send_websocket_image", send_image)

    await channel.send(
        OutgoingMessage(
            chat_id="chat-1",
            text="answer",
            images=[OutgoingImage("image-a"), OutgoingImage("image-b")],
        )
    )

    send_image.assert_awaited_once_with("chat-1", "media-b")
    assert "reason=image_send_error" in caplog.text
    assert "image_id=image-a" in caplog.text


@pytest.mark.asyncio
async def test_missing_stored_image_is_skipped(monkeypatch, caplog):
    channel = make_channel()
    request = AsyncMock(return_value={"body": {}})
    monkeypatch.setattr(channel, "_ws_request", request)
    monkeypatch.setattr(channel, "_load_stored_image", lambda image_id: None)
    upload = AsyncMock()
    monkeypatch.setattr(channel, "_upload_websocket_image", upload)

    await channel.send(
        OutgoingMessage(
            chat_id="chat-1",
            text="answer",
            images=[OutgoingImage("missing")],
        )
    )

    upload.assert_not_awaited()
    assert "reason=image_load_error" in caplog.text
    assert "image_id=missing" in caplog.text


@pytest.mark.asyncio
async def test_text_only_message_sends_only_markdown(monkeypatch):
    channel = make_channel()
    request = AsyncMock(return_value={"body": {}})
    monkeypatch.setattr(channel, "_ws_request", request)

    await channel.send(OutgoingMessage(chat_id="chat-1", text="answer"))

    request.assert_awaited_once_with(
        "aibot_send_msg",
        {
            "chatid": "chat-1",
            "msgtype": "markdown",
            "markdown": {"content": "answer"},
        },
    )


@pytest.mark.asyncio
async def test_websocket_sends_source_files_after_text_and_images(monkeypatch):
    channel = make_channel()
    events = []

    async def request(cmd, body):
        events.append((cmd, body))
        return {"body": {}}

    async def upload_media(data, filename, media_type):
        events.append(("upload", filename, media_type, data))
        return "file-media"

    async def send_media(chat_id, media_id, media_type):
        events.append(("send", chat_id, media_id, media_type))

    monkeypatch.setattr(channel, "_ws_request", request)
    monkeypatch.setattr(channel, "_load_stored_file", lambda document_id: b"source-data")
    monkeypatch.setattr(channel, "_upload_websocket_media", upload_media)
    monkeypatch.setattr(channel, "_send_websocket_media", send_media)

    await channel.send(
        OutgoingMessage(
            chat_id="chat-1",
            text="answer",
            files=[OutgoingFile(document_id="doc-1", filename="guide.docx")],
        )
    )

    assert events[0][1]["msgtype"] == "markdown"
    assert events[1:] == [
        ("upload", "guide.docx", "file", b"source-data"),
        ("send", "chat-1", "file-media", "file"),
    ]
