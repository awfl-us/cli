import asyncio
import json
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web
from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from awfl.consumer.live_responses import LiveResponses, consume_live_responses, safe_text
from awfl.consumer.sse_consumer import _forward_sse_event

SCOPE = ("project", "session")


def event(seq, **data):
    return {"responseId": "r", "attemptId": "a", "sequence": seq, **data}


class StateTests(unittest.TestCase):
    def setUp(self):
        self.renders = []
        self.state = LiveResponses(lambda: self.renders.append(True))
        self.state.select(SCOPE)

    def feed(self, kind, data):
        self.state.feed(SCOPE, "response."+kind, data)

    def test_incremental_gap_snapshot_and_final(self):
        self.feed("ready", {"requestId":"req"})
        self.feed("started", event(0))
        self.feed("delta", event(1, content="hello"))
        self.assertEqual(self.state.preview(SCOPE), "hello")
        self.feed("delta", event(1, content="duplicate"))
        self.feed("delta", event(3, content="🌍"))
        self.assertTrue(self.state.recover)
        self.assertEqual(self.state.preview(SCOPE), "hello")
        self.feed("snapshot", event(2, requestId="req", index=1, count=2, content=" ", status="response.delta"))
        self.feed("snapshot", event(2, requestId="req", index=0, count=2, content="hello", status="response.delta"))
        self.assertEqual(self.state.preview(SCOPE), "hello 🌍")
        self.assertFalse(self.state.recover)
        self.feed("provider_finished", event(4, hasText=True))
        self.assertEqual(self.state.preview(SCOPE), "hello 🌍")
        self.state.durable(SCOPE, {"responseId":"r","content":"hello 🌍","cost":0.1})
        self.assertEqual(self.state.preview(SCOPE), "")
        self.feed("snapshot", event(4, requestId="req", index=0, count=1, content="late", status="response.delta"))
        self.assertEqual(self.state.preview(SCOPE), "")

    def test_scope_attempt_failure_and_tool_only(self):
        self.feed("started", event(0))
        self.feed("delta", event(1, content="one"))
        self.feed("delta", event(2, content="bad", attemptId="b"))
        self.state.feed(("other","session"), "response.delta", event(2, content="bad"))
        self.assertEqual(self.state.preview(SCOPE), "one")
        self.feed("failed", event(2))
        self.assertEqual(self.state.preview(SCOPE), "")
        self.feed("started", event(0, responseId="r2"))
        self.feed("provider_finished", event(1, responseId="r2", hasText=False))
        self.assertEqual(self.state.preview(SCOPE), "")
        self.state.select(("project","other"))
        self.assertEqual(self.state.preview(SCOPE), "")
        self.assertEqual(safe_text("a\x1b[2J\x07b"), "a�[2J�b")

    def test_durable_before_stream_prevents_resurrection(self):
        self.state.durable(SCOPE, {"responseId":"r","content":"final"})
        self.feed("started", event(0))
        self.feed("delta", event(1, content="late"))
        self.assertEqual(self.state.preview(SCOPE), "")


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_http_reconnect_snapshot_and_scope_change(self):
        selected = SCOPE
        state = LiveResponses()
        state.select(SCOPE)
        connected = asyncio.Event()
        finish = asyncio.Event()
        observed = []
        count = 0

        async def stream(req):
            nonlocal count
            count += 1
            observed.append((req.headers["Authorization"], req.headers["x-project-id"], req.query["sessionId"]))
            response = web.StreamResponse(headers={"Content-Type":"text/event-stream"})
            await response.prepare(req)
            async def send(kind, data):
                wire = ("event: response."+kind+"\ndata: "+json.dumps(data, ensure_ascii=False)+"\n\n").encode()
                # Fragment arbitrary byte boundaries, including unicode.
                await response.write(wire[:len(wire)//2])
                await response.write(wire[len(wire)//2:])
            await send("ready", {"requestId": "req"+str(count)})
            if count == 1:
                await send("started", event(0))
                await send("delta", event(1, content="hello"))
                await send("delta", event(3, content="🌍"))
                await response.write_eof()
            else:
                await send("snapshot", event(2, requestId="req"+str(count), index=0,count=1, content="hello ",status="response.delta"))
                connected.set()
                await finish.wait()
            return response

        app = web.Application()
        app.router.add_get("/workflows/events/responses/stream", stream)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as http:
                task = asyncio.create_task(consume_live_responses(http, f"http://127.0.0.1:{port}", SCOPE, state,
                    lambda:{"Authorization":"Bearer fixture"}, lambda:selected))
                try:
                    await asyncio.wait_for(connected.wait(), 5)
                    for _ in range(100):
                        if state.preview(SCOPE) == "hello 🌍":
                            break
                        await asyncio.sleep(.01)
                    self.assertEqual(state.preview(SCOPE), "hello 🌍")
                    self.assertEqual(observed, [("Bearer fixture","project","session")]*2)
                    selected = ("project","other")
                    await asyncio.wait_for(task, 2)
                finally:
                    finish.set()
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            await runner.cleanup()

    async def test_disabled_and_legacy_server_do_not_block_durable_output(self):
        state = LiveResponses()
        state.select(SCOPE)
        selected = SCOPE
        calls = []
        seen = asyncio.Event()
        async def disabled(req):
            calls.append(req.query["sessionId"])
            if len(calls) >= 2:
                seen.set()
            return web.Response(status=503 if len(calls) == 1 else 404)
        app = web.Application()
        app.router.add_get("/workflows/events/responses/stream", disabled)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as http:
                task = asyncio.create_task(consume_live_responses(http, f"http://127.0.0.1:{port}", SCOPE, state,
                    lambda:{}, lambda:selected, retry_seconds=.01))
                try:
                    await asyncio.wait_for(seen.wait(), 3)
                    with patch("awfl.consumer.routing.process_event") as log:
                        await _forward_sse_event({"content":"legacy final"}, "message", scope="session", mcp_handler=None)
                        log.assert_called_once_with({"content":"legacy final"})
                    self.assertEqual(state.preview(SCOPE), "")
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            await runner.cleanup()

    async def test_prompt_input_preserved_while_preview_changes(self):
        state = LiveResponses()
        state.select(SCOPE)
        with create_pipe_input() as pipe:
            prompt = PromptSession(input=pipe, output=DummyOutput())
            state.invalidate = prompt.app.invalidate
            def message():
                return state.preview(SCOPE)+"\n> "
            task = asyncio.create_task(prompt.prompt_async(message))
            try:
                await asyncio.sleep(.05)
                pipe.send_text("my draft")
                await asyncio.sleep(.05)
                state.feed(SCOPE, "response.started", event(0))
                state.feed(SCOPE, "response.delta", event(1, content="streamed text"))
                await asyncio.sleep(.05)
                self.assertEqual(prompt.default_buffer.text, "my draft")
                self.assertIn("streamed text", message())
                state.durable(SCOPE, {"responseId":"r","content":"final"})
                self.assertEqual(message(), "\n> ")
                pipe.send_text("\n")
                self.assertEqual(await asyncio.wait_for(task, 2), "my draft")
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_existing_project_and_session_routing_unchanged(self):
        data = {"responseId":"r","content":"final","cost":.1,"tool_call":{"function":{"name":"READ_FILE"}}}
        with patch("awfl.consumer.routing.process_event") as log, patch("awfl.consumer.routing.handle_response") as execute:
            await _forward_sse_event(data, "message", scope="session", mcp_handler=None)
            log.assert_called_once_with(data)
            execute.assert_not_called()
            await _forward_sse_event(data, "message", scope="project", mcp_handler=None)
            execute.assert_awaited_once_with(data)
            log.assert_called_once_with(data)
