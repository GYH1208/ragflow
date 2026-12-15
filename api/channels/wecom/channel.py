from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import aiohttp
from aiohttp import web
from wechatpy.enterprise import parse_message
from wechatpy.enterprise.crypto import WeChatCrypto
from wechatpy.exceptions import InvalidSignatureException

from ..core.base import Channel, IncomingMessage, OutgoingMessage
from ..core.registry import register_channel

LOGGER = logging.getLogger(__name__)

WECOM_API_BASE = "https://qyapi.weixin.qq.com/cgi-bin"
WECOM_WS_URL = "wss://openws.work.weixin.qq.com"
WECOM_MEDIA_CHUNK_SIZE = 512 * 1024
WECOM_MEDIA_MAX_CHUNKS = 100
WECOM_WS_REQUEST_TIMEOUT = 10


@dataclass
class WeComAccount:
    account_id: str
    connection_type: str = "webhook"
    corp_id: str = ""
    agent_id: int = 0
    secret: str = ""
    token: str = ""
    aes_key: str = ""
    bot_id: str = ""
    webhook_host: str = "0.0.0.0"
    webhook_port: int = 3002
    send_pdf_reference_images: bool = False


class _SharedWebhookServer:
    """Single aiohttp server shared by all WeComChannel instances."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.app = web.Application()
        self.app.router.add_get("/wecom/{account_id}/callback", self._handle_request)
        self.app.router.add_post("/wecom/{account_id}/callback", self._handle_request)
        self.runner: Optional[web.AppRunner] = None
        self.site: Optional[web.TCPSite] = None
        self.channels: Dict[str, "WeComChannel"] = {}

    async def start(self) -> None:
        if self.runner is not None:
            return
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, self.host, self.port)
        await self.site.start()
        LOGGER.info(
            "[wecom] webhook listening on http://%s:%s/wecom/<account_id>/callback",
            self.host,
            self.port,
        )

    async def stop(self) -> None:
        if self.site is not None:
            await self.site.stop()
        if self.runner is not None:
            await self.runner.cleanup()
        self.runner = None
        self.site = None

    async def _handle_request(self, request: web.Request) -> web.Response:
        account_id = request.match_info.get("account_id", "")
        try:
            channel = self.channels.get(account_id)
            if channel is None:
                return web.Response(status=404, text="unknown account")

            signature = request.query.get("msg_signature", "")
            timestamp = request.query.get("timestamp", "")
            nonce = request.query.get("nonce", "")

            # GET = URL verification on first save in the WeCom admin console.
            if request.method == "GET":
                echo_str = request.query.get("echostr", "")
                try:
                    decrypted = channel.crypto.check_signature(signature, timestamp, nonce, echo_str)
                    return web.Response(text=decrypted)
                except InvalidSignatureException:
                    return web.Response(status=403, text="bad signature")

            # POST = encrypted inbound event.
            body = await request.text()
            try:
                xml = channel.crypto.decrypt_message(body, signature, timestamp, nonce)
            except InvalidSignatureException:
                return web.Response(status=403, text="bad signature")
            try:
                msg = parse_message(xml)
            except Exception:
                LOGGER.error("[wecom:%s] parse error", account_id, exc_info=True)
                return web.Response(text="")

            try:
                await channel.handle_decrypted_message(msg)
            except Exception:
                LOGGER.error("[wecom:%s] handler error", account_id, exc_info=True)
        except Exception:
            LOGGER.error("[wecom:%s] inbound request handling error", account_id, exc_info=True)
        # Empty 200 OK tells WeCom we accepted the event.
        return web.Response(text="")


_servers: Dict[Tuple[str, int], _SharedWebhookServer] = {}
_active_per_server: Dict[Tuple[str, int], int] = {}


async def _acquire_server(host: str, port: int) -> _SharedWebhookServer:
    key = (host, port)
    server = _servers.get(key)
    if server is None:
        server = _SharedWebhookServer(host, port)
        _servers[key] = server
        await server.start()
    _active_per_server[key] = _active_per_server.get(key, 0) + 1
    return server


async def _release_server(host: str, port: int) -> None:
    key = (host, port)
    remaining = _active_per_server.get(key, 0) - 1
    _active_per_server[key] = remaining
    if remaining <= 0:
        server = _servers.pop(key, None)
        _active_per_server.pop(key, None)
        if server is not None:
            await server.stop()


class WeComChannel(Channel):
    channel_id = "wecom"
    hides_reference_markers = True

    def __init__(self, account: WeComAccount) -> None:
        super().__init__()
        self.account = account
        self.account_id = account.account_id
        self.connection_type = (account.connection_type or "webhook").strip().lower()
        self.supports_streaming = self.connection_type == "websocket"
        self.supports_reference_images = self.connection_type == "websocket"
        self.supports_source_files = self.connection_type == "websocket"
        self.crypto = WeChatCrypto(account.token, account.aes_key, account.corp_id) if self.connection_type == "webhook" else None
        self._server: Optional[_SharedWebhookServer] = None
        self._access_token: Optional[str] = None
        self._access_token_expires_at: float = 0.0
        self._access_token_lock = asyncio.Lock()
        self._ws_task: Optional[asyncio.Task] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._ws_send_lock: Optional[asyncio.Lock] = None
        self._ws_pending: dict[str, asyncio.Future] = {}
        self._ws_callback_tasks: set[asyncio.Task] = set()
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._stop_requested = False

    def allows_reference_image(
        self,
        chunk: dict[str, Any],
        *,
        dialog_allows_pdf_images: bool = False,
    ) -> bool:
        filename = str(chunk.get("document_name") or chunk.get("docnm_kwd") or "").strip()
        if not filename:
            LOGGER.warning(
                "[wecom:%s] reference image skipped reason=missing_document_name image_id=%s",
                self.account_id,
                chunk.get("image_id") or chunk.get("img_id") or "",
            )
            return False
        if not filename.casefold().endswith(".pdf"):
            return True

        if self.account.send_pdf_reference_images is not True:
            LOGGER.info(
                "[wecom:%s] reference image skipped reason=channel_pdf_images_disabled image_id=%s",
                self.account_id,
                chunk.get("image_id") or chunk.get("img_id") or "",
            )
            return False

        if dialog_allows_pdf_images is not True:
            LOGGER.info(
                "[wecom:%s] reference image skipped reason=dialog_pdf_images_disabled image_id=%s",
                self.account_id,
                chunk.get("image_id") or chunk.get("img_id") or "",
            )
            return False

        return True

    async def start(self) -> None:
        self._stop_requested = False
        if self.connection_type == "websocket":
            if self._ws_task and not self._ws_task.done():
                return
            self._ws_send_lock = asyncio.Lock()
            self._ws_task = asyncio.create_task(
                self._run_websocket(),
                name=f"wecom-ws-{self.account_id}",
            )
            LOGGER.info(
                "[wecom:%s] starting websocket client (bot_id=%s)",
                self.account_id,
                self.account.bot_id,
            )
            return

        self._server = await _acquire_server(self.account.webhook_host, self.account.webhook_port)
        self._server.channels[self.account_id] = self
        LOGGER.info(
            "[wecom:%s] registered at path /wecom/%s/callback (agent_id=%s)",
            self.account_id,
            self.account_id,
            self.account.agent_id,
        )

    async def stop(self, *, drain_timeout: float = 0) -> None:
        # Keep the reader alive for ACKs. A credential change still stops immediately.
        if drain_timeout and self._ws_callback_tasks:
            try:
                async with asyncio.timeout(drain_timeout):
                    while self._ws_callback_tasks:
                        await asyncio.wait(tuple(self._ws_callback_tasks))
            except TimeoutError:
                LOGGER.warning("[wecom:%s] shutdown interrupted %d callbacks", self.account_id, len(self._ws_callback_tasks))
        self._stop_requested = True
        self._fail_pending_requests(ConnectionError("wecom channel stopped"))
        callback_tasks = list(self._ws_callback_tasks)
        for task in callback_tasks:
            task.cancel()
        if callback_tasks:
            await asyncio.gather(*callback_tasks, return_exceptions=True)
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except BaseException:
                pass
            self._heartbeat_task = None
        if self._ws is not None and not self._ws.closed:
            try:
                await self._ws.close()
            except Exception:
                pass
        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
            try:
                await self._ws_task
            except BaseException:
                pass
        self._ws_task = None
        self._ws = None
        if self._server is not None:
            self._server.channels.pop(self.account_id, None)
            await _release_server(self.account.webhook_host, self.account.webhook_port)
            self._server = None

    async def _handle_text_message(
        self,
        *,
        chat_id: str,
        sender_id: str,
        message_id: str,
        text: str,
        raw: Any,
        business_id: str = "",
        chat_type: str = "p2p",
    ) -> None:
        try:
            if not (text or "").strip():
                return
            incoming = IncomingMessage(
                channel=self.channel_id,
                account_id=self.account_id,
                chat_id=chat_id,
                chat_type=chat_type,
                message_id=message_id,
                sender_id=sender_id,
                business_id=business_id,
                text=text,
                raw=raw,
            )
            await self._dispatch(incoming)
        except Exception:
            LOGGER.error(
                "[wecom:%s] inbound message handling error",
                self.account_id,
                exc_info=True,
            )

    async def handle_decrypted_message(self, msg) -> None:
        # Short-connection webhook mode.
        try:
            if getattr(msg, "type", "") != "text":
                return
            user_id = str(getattr(msg, "source", "") or "")
            if not user_id:
                return
            await self._handle_text_message(
                chat_id=user_id,
                sender_id=user_id,
                message_id=str(getattr(msg, "id", "") or ""),
                business_id=str(getattr(msg, "id", "") or ""),
                text=getattr(msg, "content", "") or "",
                raw=msg,
                chat_type="p2p",
            )
        except Exception:
            LOGGER.error(
                "[wecom:%s] inbound message handling error",
                self.account_id,
                exc_info=True,
            )

    async def _run_websocket(self) -> None:
        while not self._stop_requested:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.ws_connect(WECOM_WS_URL, heartbeat=None) as ws:
                        self._ws = ws
                        LOGGER.info(
                            "[wecom:%s] websocket connected",
                            self.account_id,
                        )
                        await self._subscribe_websocket(ws)
                        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
                        async for msg in ws:
                            if self._stop_requested:
                                break
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                await self._handle_ws_payload(msg.data)
                            elif msg.type == aiohttp.WSMsgType.BINARY:
                                await self._handle_ws_payload(msg.data.decode("utf-8", "ignore"))
                            elif msg.type == aiohttp.WSMsgType.PONG:
                                LOGGER.debug("[wecom:%s] websocket pong", self.account_id)
                            elif msg.type in (
                                aiohttp.WSMsgType.CLOSE,
                                aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                break
            except PermissionError as ex:
                self._stop_requested = True
                LOGGER.error(
                    "[wecom:%s] websocket auth failed; stop reconnecting: %s",
                    self.account_id,
                    ex,
                )
                break
            except asyncio.CancelledError:
                break
            except Exception:
                LOGGER.error(
                    "[wecom:%s] websocket loop error",
                    self.account_id,
                    exc_info=True,
                )
            finally:
                self._fail_pending_requests(ConnectionError("wecom websocket disconnected"))
                if self._heartbeat_task and not self._heartbeat_task.done():
                    self._heartbeat_task.cancel()
                    try:
                        await self._heartbeat_task
                    except BaseException:
                        pass
                self._heartbeat_task = None
                self._ws = None
            if not self._stop_requested:
                await asyncio.sleep(3)

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            while not self._stop_requested and not ws.closed:
                await asyncio.sleep(25)
                await ws.ping()
                LOGGER.debug("[wecom:%s] websocket ping", self.account_id)
        except asyncio.CancelledError:
            pass
        except Exception:
            LOGGER.error("[wecom:%s] websocket heartbeat failed", self.account_id, exc_info=True)

    async def _subscribe_websocket(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        if not self.account.bot_id:
            raise RuntimeError(f"wecom account '{self.account_id}' missing bot_id")
        payload = {
            "cmd": "aibot_subscribe",
            "headers": {"req_id": f"req-{time.time_ns()}"},
            "body": {
                "bot_id": self.account.bot_id,
                "secret": self.account.secret,
            },
        }
        await ws.send_json(payload)
        LOGGER.info("[wecom:%s] websocket subscribe sent", self.account_id)
        try:
            resp = await asyncio.wait_for(ws.receive_json(), timeout=10)
        except Exception as err:
            raise RuntimeError("wecom websocket subscribe ack timeout") from err
        if not isinstance(resp, dict):
            raise RuntimeError(f"wecom websocket subscribe response invalid: {resp!r}")
        if resp.get("cmd") != "aibot_subscribe":
            LOGGER.warning(
                "[wecom:%s] unexpected subscribe response: %s",
                self.account_id,
                resp,
            )
        errcode = int(resp.get("errcode", 0) or 0)
        if errcode != 0:
            if errcode == 853000:
                raise PermissionError(f"wecom websocket subscribe failed: invalid bot_id or secret: {resp}")
            raise RuntimeError(f"wecom websocket subscribe failed: {resp}")
        LOGGER.info("[wecom:%s] websocket subscribed", self.account_id)

    async def _handle_ws_payload(self, payload: str) -> None:
        if not payload:
            return
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            LOGGER.error(
                "[wecom:%s] invalid websocket payload: %r",
                self.account_id,
                payload[:200],
            )
            return
        if not isinstance(obj, dict):
            LOGGER.error(
                "[wecom:%s] websocket payload must be an object: %r",
                self.account_id,
                obj,
            )
            return
        cmd = str(obj.get("cmd") or "")
        headers = obj.get("headers") or {}
        if not isinstance(headers, dict):
            LOGGER.error(
                "[wecom:%s] websocket headers must be an object: %r",
                self.account_id,
                headers,
            )
            return
        body = obj.get("body") or {}
        req_id = str(headers.get("req_id") or "")
        pending = self._ws_pending.get(req_id)
        if pending is not None and not pending.done():
            raw_errcode = obj.get("errcode")
            try:
                if raw_errcode is None:
                    raise ValueError("missing errcode")
                errcode = int(raw_errcode)
            except (TypeError, ValueError):
                pending.set_exception(RuntimeError(f"wecom websocket response has invalid errcode: {raw_errcode!r}"))
                return
            if errcode:
                pending.set_exception(RuntimeError(f"wecom websocket request failed ({errcode}): {obj.get('errmsg') or obj}"))
            else:
                pending.set_result(obj)
            return
        if cmd == "aibot_msg_callback":
            self._schedule_ws_callback(self._handle_ws_message(headers, body, obj))
            return
        if cmd == "aibot_event_callback":
            self._schedule_ws_callback(self._handle_ws_event(headers, body, obj))
            return
        if cmd in ("aibot_subscribe", "aibot_respond_msg", "aibot_respond_welcome_msg"):
            errcode = obj.get("errcode")
            if errcode not in (None, 0, "0"):
                LOGGER.error("[wecom:%s] websocket response error: %s", self.account_id, obj)
            else:
                LOGGER.debug("[wecom:%s] websocket response: %s", self.account_id, obj)
            return
        LOGGER.debug("[wecom:%s] websocket ignored cmd=%s", self.account_id, cmd)

    def _schedule_ws_callback(self, callback) -> None:
        task = asyncio.create_task(callback)
        self._ws_callback_tasks.add(task)
        task.add_done_callback(self._on_ws_callback_done)

    def _on_ws_callback_done(self, task: asyncio.Task) -> None:
        self._ws_callback_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            LOGGER.error(
                "[wecom:%s] websocket callback failed",
                self.account_id,
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _ws_request(self, cmd: str, body: dict, *, request_id: str | None = None) -> dict:
        if self._ws is None or self._ws.closed:
            raise ConnectionError("wecom websocket is not connected")

        req_id = request_id or f"req-{time.time_ns()}"
        future = asyncio.get_running_loop().create_future()
        self._ws_pending[req_id] = future
        payload = {
            "cmd": cmd,
            "headers": {"req_id": req_id},
            "body": body,
        }
        try:
            if self._ws_send_lock is None:
                self._ws_send_lock = asyncio.Lock()
            async with self._ws_send_lock:
                await self._ws.send_json(payload)
            return await asyncio.wait_for(future, timeout=WECOM_WS_REQUEST_TIMEOUT)
        finally:
            self._ws_pending.pop(req_id, None)

    def _fail_pending_requests(self, error: BaseException) -> None:
        pending_requests = list(self._ws_pending.values())
        self._ws_pending.clear()
        for future in pending_requests:
            if not future.done():
                future.set_exception(error)

    async def _upload_websocket_media(self, data: bytes, filename: str, media_type: str) -> str:
        if media_type not in {"file", "image"}:
            raise ValueError(f"unsupported wecom media type: {media_type}")
        if not data:
            raise ValueError(f"wecom {media_type} upload requires non-empty data")

        total_chunks = (len(data) + WECOM_MEDIA_CHUNK_SIZE - 1) // WECOM_MEDIA_CHUNK_SIZE
        if total_chunks > WECOM_MEDIA_MAX_CHUNKS:
            raise ValueError(f"wecom {media_type} upload exceeds {WECOM_MEDIA_MAX_CHUNKS} chunks")
        init_response = await self._ws_request(
            "aibot_upload_media_init",
            {
                "type": media_type,
                "filename": filename,
                "total_size": len(data),
                "total_chunks": total_chunks,
                "md5": hashlib.md5(data).hexdigest(),
            },
        )
        upload_id = str((init_response.get("body") or {}).get("upload_id") or "")
        if not upload_id:
            raise RuntimeError("wecom aibot_upload_media_init response missing upload_id")

        for chunk_index in range(total_chunks):
            start = chunk_index * WECOM_MEDIA_CHUNK_SIZE
            chunk = data[start : start + WECOM_MEDIA_CHUNK_SIZE]
            await self._ws_request(
                "aibot_upload_media_chunk",
                {
                    "upload_id": upload_id,
                    "chunk_index": chunk_index,
                    "base64_data": base64.b64encode(chunk).decode("ascii"),
                },
            )

        finish_response = await self._ws_request(
            "aibot_upload_media_finish",
            {"upload_id": upload_id},
        )
        media_id = str((finish_response.get("body") or {}).get("media_id") or "")
        if not media_id:
            raise RuntimeError("wecom aibot_upload_media_finish response missing media_id")
        return media_id

    async def _upload_websocket_image(self, image: bytes, filename: str) -> str:
        return await self._upload_websocket_media(image, filename, "image")

    async def _send_websocket_media(self, chat_id: str, media_id: str, media_type: str) -> None:
        if media_type not in {"file", "image"}:
            raise ValueError(f"unsupported wecom media type: {media_type}")
        await self._ws_request(
            "aibot_send_msg",
            {
                "chatid": chat_id,
                "msgtype": media_type,
                media_type: {"media_id": media_id},
            },
        )

    async def _send_websocket_image(self, chat_id: str, media_id: str) -> None:
        await self._send_websocket_media(chat_id, media_id, "image")

    @staticmethod
    def _load_stored_image(image_id: str) -> Optional[bytes]:
        parts = image_id.split("-", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return None
        from common import settings

        return settings.STORAGE_IMPL.get(bucket=parts[0], fnm=parts[1])

    @staticmethod
    def _load_stored_file(document_id: str) -> Optional[bytes]:
        from api.db.services.file2document_service import File2DocumentService
        from common import settings

        bucket, object_name = File2DocumentService.get_storage_address(doc_id=document_id)
        return settings.STORAGE_IMPL.get(bucket=bucket, fnm=object_name)

    async def _handle_ws_message(self, headers: Any, body: Any, raw: Any) -> None:
        if not isinstance(body, dict):
            return
        msgtype = str(body.get("msgtype") or "")
        if msgtype == "text":
            content = str((body.get("text") or {}).get("content") or "")
        elif msgtype == "voice":
            content = str((body.get("voice") or {}).get("content") or "")
        else:
            return
        sender = body.get("from") or {}
        sender_id = str(sender.get("userid") or "")
        if not sender_id:
            return
        chat_type = str(body.get("chattype") or "")
        chat_id = str(body.get("chatid") or sender_id or "")
        req_id = str((headers or {}).get("req_id") or body.get("msgid") or "")
        LOGGER.info(
            "[wecom:%s] inbound message user_id=%s chat_id=%s chat_type=%s req_id=%s",
            self.account_id,
            sender_id,
            chat_id,
            chat_type,
            req_id,
        )
        await self._handle_text_message(
            chat_id=chat_id or sender_id,
            sender_id=sender_id,
            message_id=req_id,
            business_id=str(body.get("msgid") or ""),
            text=content,
            raw=raw,
            chat_type="group" if chat_type == "group" else "p2p",
        )

    async def _handle_ws_event(self, headers: Any, body: Any, raw: Any) -> None:
        if not isinstance(body, dict):
            return
        event = body.get("event") or {}
        event_type = str(event.get("eventtype") or "")
        req_id = str((headers or {}).get("req_id") or body.get("msgid") or "")
        LOGGER.info(
            "[wecom:%s] websocket event=%s req_id=%s",
            self.account_id,
            event_type or "unknown",
            req_id,
        )
        if event_type == "disconnected_event":
            self._stop_requested = True
            if self._ws is not None and not self._ws.closed:
                await self._ws.close()
            return
        # Other events are accepted but do not trigger the RAG handler.

    async def _get_access_token(self) -> str:
        async with self._access_token_lock:
            now = time.time()
            if self._access_token and now < self._access_token_expires_at:
                return self._access_token
            params = {
                "corpid": self.account.corp_id,
                "corpsecret": self.account.secret,
            }
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{WECOM_API_BASE}/gettoken", params=params) as resp:
                    data = await resp.json(content_type=None)
            if data.get("errcode", 0) != 0 or "access_token" not in data:
                raise RuntimeError(f"wecom gettoken failed: {data}")
            self._access_token = data["access_token"]
            # 60s safety margin against clock skew / in-flight calls.
            self._access_token_expires_at = now + int(data.get("expires_in", 7200)) - 60
            return self._access_token

    async def send(self, message: OutgoingMessage) -> bool:
        if self.connection_type == "websocket":
            return await self._send_websocket_message(message)

        if not message.chat_id:
            LOGGER.error("[wecom:%s] missing chat_id; cannot send", self.account_id)
            return False
        try:
            token = await self._get_access_token()
        except Exception:
            LOGGER.error("[wecom:%s] access_token error", self.account_id, exc_info=True)
            return False

        payload = {
            "touser": message.chat_id,
            "msgtype": "text",
            "agentid": int(self.account.agent_id),
            "text": {"content": message.text},
            "safe": 0,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{WECOM_API_BASE}/message/send",
                    params={"access_token": token},
                    json=payload,
                ) as resp:
                    data = await resp.json(content_type=None)
        except Exception:
            LOGGER.error("[wecom:%s] send transport error", self.account_id, exc_info=True)
            return False

        if data.get("errcode", 0) != 0:
            # 40014 / 42001 = access_token expired or invalid; drop cache.
            if data.get("errcode") in (40014, 42001):
                self._access_token = None
                self._access_token_expires_at = 0.0
            LOGGER.error("[wecom:%s] send failed: %s", self.account_id, data)
            return False
        return True

    async def _send_websocket_message(self, message: OutgoingMessage) -> bool:
        if not message.text and not message.images and not message.files:
            LOGGER.error("[wecom:%s] empty websocket message", self.account_id)
            return False
        if self._ws is None or self._ws.closed:
            LOGGER.error("[wecom:%s] websocket is not connected", self.account_id)
            return False

        sent_any = False
        if message.text:
            try:
                await self._ws_request(
                    "aibot_send_msg",
                    {
                        "chatid": message.chat_id,
                        "msgtype": "markdown",
                        "markdown": {"content": message.text},
                    },
                )
                sent_any = True
                LOGGER.info(
                    "[wecom:%s] websocket reply sent chat_id=%s",
                    self.account_id,
                    message.chat_id,
                )
            except Exception:
                LOGGER.error("[wecom:%s] websocket send failed", self.account_id, exc_info=True)
                return False

        attachments_sent = await self._send_websocket_attachments(
            message
        )
        return sent_any or attachments_sent

    async def send_stream(
        self,
        message: OutgoingMessage,
        stream_id: str,
        finish: bool,
    ) -> bool | None:
        if self.connection_type != "websocket":
            return await super().send_stream(
                message,
                stream_id,
                finish,
            )
        if not message.reply_to_message_id:
            raise ValueError("wecom stream reply requires reply_to_message_id")
        if not stream_id:
            raise ValueError("wecom stream reply requires stream_id")
        if not message.text:
            raise ValueError("wecom stream reply requires non-empty text")

        payload = {"msgtype": "stream", "stream": {"id": stream_id, "content": message.text, "finish": finish}}
        try:
            await self._ws_request("aibot_respond_msg", payload, request_id=message.reply_to_message_id)
        except (Exception, asyncio.CancelledError):
            if finish:
                LOGGER.warning("[wecom:%s] final text unconfirmed req_id=%s", self.account_id, message.reply_to_message_id)
            raise
        if finish:
            LOGGER.info("[wecom:%s] final text acknowledged req_id=%s", self.account_id, message.reply_to_message_id)
            await self._send_websocket_attachments(message)
        return True

    async def _send_websocket_attachments(
        self,
        message: OutgoingMessage,
    ) -> bool:
        sent_any = False
        for image in message.images:
            try:
                image_data = self._load_stored_image(image.image_id)
                if not image_data:
                    LOGGER.error(
                        "[wecom:%s] image skipped "
                        "reason=image_load_error image_id=%s",
                        self.account_id,
                        image.image_id,
                    )
                    continue
                object_name = image.image_id.split("-", 1)[-1].rsplit("/", 1)[-1]
                filename = object_name
                if not filename.lower().endswith((".jpg", ".jpeg", ".png")):
                    filename = f"{filename}.jpg"
                media_id = await self._upload_websocket_image(image_data, filename)
                await self._send_websocket_image(message.chat_id, media_id)
                sent_any = True
                LOGGER.info(
                    "[wecom:%s] websocket image sent chat_id=%s image_id=%s",
                    self.account_id,
                    message.chat_id,
                    image.image_id,
                )
            except Exception:
                LOGGER.exception(
                    "[wecom:%s] image send failed "
                    "reason=image_send_error image_id=%s",
                    self.account_id,
                    image.image_id,
                )

        for source_file in message.files:
            try:
                file_data = self._load_stored_file(source_file.document_id)
                if not file_data:
                    LOGGER.error(
                        "[wecom:%s] source file not found document_id=%s",
                        self.account_id,
                        source_file.document_id,
                    )
                    continue
                media_id = await self._upload_websocket_media(file_data, source_file.filename, "file")
                await self._send_websocket_media(message.chat_id, media_id, "file")
                sent_any = True
                LOGGER.info(
                    "[wecom:%s] websocket source file sent chat_id=%s document_id=%s",
                    self.account_id,
                    message.chat_id,
                    source_file.document_id,
                )
            except Exception:
                LOGGER.error(
                    "[wecom:%s] websocket source file send failed document_id=%s",
                    self.account_id,
                    source_file.document_id,
                    exc_info=True,
                )
        return sent_any


def _build(account_id: str, cfg: dict) -> Channel:
    connection_type = str(cfg.get("connection_type") or "webhook").strip().lower()
    if connection_type == "websocket":
        required = ("bot_id", "secret")
    else:
        required = ("corp_id", "agent_id", "secret", "token", "aes_key")
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        raise ValueError(f"wecom account '{account_id}' missing required fields: {missing}")
    agent_id = 0
    aes_key = ""
    corp_id = str(cfg.get("corp_id") or "")
    token = str(cfg.get("token") or "")
    bot_id = str(cfg.get("bot_id") or "")
    if connection_type == "webhook":
        try:
            agent_id = int(cfg["agent_id"])
        except (TypeError, ValueError) as err:
            raise ValueError(f"wecom account '{account_id}' agent_id must be int: {err}") from err
        # WeCom EncodingAESKey is always 43 characters; reject placeholders early so
        # the failure is a clear message instead of a base64 "Incorrect padding" error.
        aes_key = str(cfg["aes_key"])
        if len(aes_key) != 43:
            raise ValueError(f"wecom account '{account_id}' aes_key (EncodingAESKey) must be 43 characters, got {len(aes_key)}")
    return WeComChannel(
        WeComAccount(
            account_id=account_id,
            connection_type=connection_type,
            corp_id=corp_id,
            agent_id=agent_id,
            secret=str(cfg["secret"]),
            token=token,
            aes_key=aes_key,
            bot_id=bot_id,
            webhook_host=str(cfg.get("webhook_host", "0.0.0.0")),
            webhook_port=int(cfg.get("webhook_port", 3002)),
            send_pdf_reference_images=cfg.get("send_pdf_reference_images") is True,
        )
    )


register_channel("wecom", _build)
