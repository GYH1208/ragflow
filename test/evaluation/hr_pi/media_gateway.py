"""Private-chat WebSocket peer. Reassemble the actual outbound wire bytes before scoring."""

import asyncio
import base64
import hashlib
from io import BytesIO
from time import perf_counter

from aiohttp import web
from PIL import Image
from pypdf import PdfReader

from test.evaluation.hr_pi.media_fixture import BY_ID, DOCS, file_bytes, image_bytes


def digest(data):
    return hashlib.sha256(data).hexdigest()


class LocalGateway:
    def __init__(self, captures=None):
        self.captures = captures
        self.ready = asyncio.Event()
        self.websocket = None
        self.events = []
        self.uploads = {}
        self.media = {}
        self.receipts = {}
        self.byte_sources = {digest(image_bytes(k)): k for k, row in BY_ID.items() if row[4]}
        self.byte_sources.update({digest(file_bytes(d)): d for d in DOCS})

    async def connect(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.websocket = ws
        async for frame in ws:
            packet = frame.json()
            cmd, rid, body = packet["cmd"], packet["headers"]["req_id"], packet["body"]
            ack = {"cmd": cmd, "headers": {"req_id": rid}, "errcode": 0, "body": {}}
            if cmd == "aibot_subscribe":
                self.ready.set()
            elif cmd == "aibot_respond_msg":
                self.events.append(
                    {
                        "type": "text",
                        "request": rid,
                        "chat": self.receipts.get(rid),
                        "elapsed_ms": self.elapsed(),
                        "text": body["stream"]["content"],
                        "finish": body["stream"]["finish"],
                        "stream": body["stream"]["id"],
                    }
                )
            elif cmd == "aibot_upload_media_init":
                uid = f"upload-{len(self.uploads)}"
                self.uploads[uid] = {**body, "parts": []}
                ack["body"] = {"upload_id": uid}
            elif cmd == "aibot_upload_media_chunk":
                upload = self.uploads[body["upload_id"]]
                assert len(upload["parts"]) == body["chunk_index"]
                upload["parts"].append(base64.b64decode(body["base64_data"], validate=True))
            elif cmd == "aibot_upload_media_finish":
                uid = body["upload_id"]
                upload = self.uploads[uid]
                raw = b"".join(upload["parts"])
                assert len(upload["parts"]) == upload["total_chunks"] and len(raw) == upload["total_size"]
                assert hashlib.md5(raw).hexdigest() == upload["md5"]
                kind = upload["type"]
                if kind == "image":
                    with Image.open(BytesIO(raw)) as img:
                        img.load()
                        verification = f"{img.format} {img.width}x{img.height}"
                elif upload["filename"].endswith(".pdf"):
                    verification = f"PDF {len(PdfReader(BytesIO(raw)).pages)} page(s)"
                else:
                    assert raw.decode().startswith("# ")
                    verification = "UTF-8 Markdown"
                self.media[uid] = {
                    "type": kind,
                    "filename": upload["filename"],
                    "byte_count": len(raw),
                    "sha256": digest(raw),
                    "decoded": verification,
                    "byte_source": self.byte_sources.get(digest(raw)),
                    "upload_id": uid,
                }
                ack["body"] = {"media_id": uid}
            elif cmd == "aibot_send_msg":
                kind = body["msgtype"]
                media = self.media[body[kind]["media_id"]]
                assert media["type"] == kind
                if self.captures is not None:
                    suffix = media["filename"].rsplit(".", 1)[-1]
                    target = self.captures / f"{self.case_id}-{kind}.{suffix}"
                    with target.open("xb") as captured:
                        captured.write(b"".join(self.uploads[media["upload_id"]]["parts"]))
                self.events.append(dict(**media, chat=body["chatid"], elapsed_ms=self.elapsed()))
            else:
                raise AssertionError(f"Unexpected command {cmd}")
            await ws.send_json(ack)
        return ws

    def elapsed(self):
        return round((perf_counter() - self.started) * 1000, 2)

    async def incoming(self, case):
        self.case_id = case.id
        actor = "virtual-" + case.actor
        self.events = []
        self.started = perf_counter()
        self.receipts["req-" + case.id] = actor
        await self.websocket.send_json(
            {
                "cmd": "aibot_msg_callback",
                "headers": {"req_id": "req-" + case.id},
                "body": {"msgid": "turn-" + case.id, "msgtype": "text", "chattype": "single", "chatid": actor, "from": {"userid": actor}, "text": {"content": case.question}},
            }
        )
