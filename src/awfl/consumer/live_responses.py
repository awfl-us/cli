"""Optional, transient interactive response preview; never dispatches tools."""
import asyncio
import json
import re
import time
from dataclasses import dataclass, field

import aiohttp

from .sse_parser import SSEParser

MAX_TEXT = 128 * 1024
TTL = 300
TYPES = {"response.started", "response.delta", "response.provider_finished", "response.failed"}


def _id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value)) and value != "null"


def _seq(value):
    return type(value) is int and 0 <= value < 2**53


def safe_text(text):
    # Never render provider-supplied terminal escapes or other control codes.
    return "".join(c if c in "\n\t" or (ord(c) >= 32 and not 127 <= ord(c) <= 159) else "\ufffd" for c in text)


@dataclass
class Response:
    attempt: str
    sequence: int = -1
    text: str = ""
    updated: float = field(default_factory=time.monotonic)
    pending: dict = field(default_factory=dict)
    snapshot: dict | None = None


class LiveResponses:
    def __init__(self, invalidate=lambda: None):
        self.invalidate = invalidate
        self.scope = None
        self.responses = {}
        self.settled = {}
        self.request_id = None
        self.recover = False

    def select(self, scope):
        if scope != self.scope:
            self.scope = scope
            self.responses.clear()
            self.settled.clear()
            self.request_id = None
            self.recover = False
            self.invalidate()

    def prune(self):
        now = time.monotonic()
        expired = [k for k, r in self.responses.items() if now - r.updated > TTL]
        for k in expired:
            self.settle(k)
        self.settled = {k: v for k, v in self.settled.items() if now-v <= TTL}

    def settle(self, rid):
        if not _id(rid):
            return
        existed = self.responses.pop(rid, None)
        self.settled[rid] = time.monotonic()
        while len(self.settled) > 2048:
            self.settled.pop(next(iter(self.settled)))
        if existed:
            self.invalidate()

    def durable(self, scope, event):
        if scope == self.scope and isinstance(event.get("content"), str):
            self.settle(event.get("responseId"))

    def preview(self, scope, rows=8):
        if scope != self.scope:
            return ""
        lines = safe_text("\n".join(r.text for r in self.responses.values() if r.text)).splitlines()
        if not lines:
            return ""
        return ("…\n" if len(lines)>rows else "") + "\n".join(lines[-rows:])[-4096:]

    def prompt(self, scope, workflow):
        preview = self.preview(scope)
        return (f"🗣️ {preview}\n" if preview else "") + f"🧐 {workflow} > "

    def _apply(self, r, kind, data):
        r.sequence = data["sequence"]
        r.updated = time.monotonic()
        if kind == "response.delta":
            r.text += data["content"]
        elif kind == "response.failed" or kind == "response.provider_finished" and data.get("hasText") is False:
            r.text = ""

    def _drain(self, r):
        r.pending = {k: v for k, v in r.pending.items() if k > r.sequence}
        while r.sequence+1 in r.pending:
            self._apply(r, *r.pending.pop(r.sequence+1))

    def feed(self, scope, kind, data):
        if scope != self.scope or not isinstance(data, dict):
            return
        self.prune()
        if kind == "response.ready":
            if _id(data.get("requestId")):
                self.request_id = data["requestId"]
                self.recover = False
            return
        if kind == "response.gap":
            self.recover = True
            return
        rid, attempt, seq = (data.get(k) for k in ("responseId", "attemptId", "sequence"))
        if not (_id(rid) and _id(attempt) and _seq(seq)) or rid in self.settled:
            return
        if kind not in TYPES and kind != "response.snapshot":
            return
        r = self.responses.get(rid)
        if r and r.attempt != attempt:
            return
        if kind == "response.snapshot":
            index, count, content = (data.get(k) for k in ("index", "count", "content"))
            if not (self.request_id and data.get("requestId") == self.request_id and
                    _seq(index) and _seq(count) and 0 <= index < count <= 320 and
                    isinstance(content, str) and len(content) <= 8192 and data.get("status") in TYPES):
                return
        elif kind == "response.delta" and not (isinstance(data.get("content"), str) and len(data["content"]) <= 8192):
            return
        if not r:
            if len(self.responses) >= 64:
                self.recover = True
                return
            r = self.responses[rid] = Response(attempt)
        if kind == "response.snapshot":
            if seq < r.sequence:
                return
            snapshot = r.snapshot
            if not snapshot or (snapshot["request"], snapshot["sequence"]) != (self.request_id, seq):
                snapshot = r.snapshot = {"request": self.request_id, "sequence": seq, "count": count,
                    "status": data["status"], "parts": {}}
            if snapshot["count"] != count or snapshot["status"] != data["status"]:
                self.recover = True
                return
            snapshot["parts"][index] = content
            if sum(len(p) for p in snapshot["parts"].values()) > MAX_TEXT:
                r.snapshot = None
                self.recover = True
                return
            if len(snapshot["parts"]) != count:
                return
            r.text = "".join(snapshot["parts"][i] for i in range(count))
            terminal = data.get("terminal")
            terminal = terminal if isinstance(terminal, dict) else {}
            self._apply(r, data["status"] if data["status"] != "response.delta" else "response.started",
                        {"sequence": seq, "hasText": terminal.get("hasText")})
            r.snapshot = None
            self._drain(r)
        else:
            if seq <= r.sequence or seq in r.pending:
                return
            if seq != r.sequence+1:
                if len(r.pending) < 256 and sum(len(p[1].get("content") or "") for p in r.pending.values()) + len(data.get("content") or "") <= MAX_TEXT:
                    r.pending[seq] = (kind, data)
                self.recover = True
                return
            self._apply(r, kind, data)
            self._drain(r)
        if len(r.text) > MAX_TEXT:
            self.settle(rid)
        self.recover = any(x.pending for x in self.responses.values())
        self.invalidate()


async def consume_live_responses(http, origin, scope, state, auth_headers, current_scope, *, retry_seconds=30):
    """One optional session stream. Scope changes cancel even a silent socket."""
    project, session = scope
    delay = .5
    while current_scope() == scope:
        ready = False
        try:
            headers = {**auth_headers(), "x-project-id": project, "Accept": "text/event-stream"}
            async with http.get(origin.rstrip("/")+"/workflows/events/responses/stream",
                                params={"sessionId": session}, headers=headers,
                                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30)) as response:
                if response.status != 200 or "text/event-stream" not in response.headers.get("Content-Type", ""):
                    await asyncio.sleep(retry_seconds if response.status in (401,403,404,503) else delay)
                    continue
                parser = SSEParser()
                gap_since = None
                frame_size = 0
                ready_deadline = time.monotonic()+15
                pending_read = None
                try:
                    while current_scope() == scope:
                        if pending_read is None:
                            pending_read = asyncio.create_task(response.content.readline())
                        done, _ = await asyncio.wait({pending_read}, timeout=.25)
                        now = time.monotonic()
                        state.prune()
                        if not ready and now > ready_deadline or gap_since and now-gap_since > 1:
                            break
                        if not done:
                            continue
                        raw = pending_read.result()
                        pending_read = None
                        if not raw:
                            break
                        frame_size += len(raw)
                        if frame_size > 262144:
                            raise ValueError("SSE frame too large")
                        if not raw.strip():
                            frame_size = 0
                        event = parser.feed_line(raw.decode("utf-8"))
                        if not event or not event["data"]:
                            continue
                        kind = event["event"]
                        data = json.loads(event["data"])
                        if current_scope() != scope:
                            break
                        if kind == "response.ready":
                            ready = True
                            delay = .5
                        state.feed(scope, kind, data)
                        gap_since = (gap_since or now) if state.recover else None
                finally:
                    if pending_read:
                        pending_read.cancel()
                        await asyncio.gather(pending_read, return_exceptions=True)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError, RuntimeError):
            pass
        if current_scope() != scope:
            break
        await asyncio.sleep(delay)
        delay = min(15, delay*2)


async def supervise_live_responses(state, get_scope, origin, auth_headers):
    """Keep one child connection for the selected session, independent of tool SSE."""
    child = None
    scope = None
    async with aiohttp.ClientSession() as http:
        try:
            while True:
                selected = get_scope()
                state.prune()
                if selected != scope or child and child.done():
                    if child:
                        child.cancel()
                        await asyncio.gather(child, return_exceptions=True)
                        child = None
                    scope = selected
                    state.select(scope)
                    if scope:
                        child = asyncio.create_task(consume_live_responses(http, origin, scope, state, auth_headers, get_scope))
                await asyncio.sleep(.25)
        finally:
            if child:
                child.cancel()
                await asyncio.gather(child, return_exceptions=True)
            state.select(None)
