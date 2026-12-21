"""End to end against a fake ChatHub. Run: python -m unittest discover -s tests"""
import base64
import json
import os
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from m365_proxy import auth, server
from m365_proxy.tools import parse_tool_call, render_call

RS = "\x1e"
BASH = {"name": "bash", "parameters": {"properties": {"command": {"type": "string"}}, "required": ["command"]}}
EDIT = {"name": "edit", "parameters": {"properties": {"path": {}, "old_string": {}, "new_string": {}},
                                       "required": ["path", "old_string", "new_string"]}}


class Units(unittest.TestCase):
    def test_totp_rfc6238(self):
        self.assertEqual(auth.totp(base64.b32encode(b"12345678901234567890").decode(), 59), "287082")

    def test_round_trips(self):
        for tool, args in [(BASH, {"command": "cat <<'EOF'\n```py\nx\n```\nEOF"}),
                           (EDIT, {"path": "a.py", "old_string": "x = 1", "new_string": "x = 2"})]:
            _, call = parse_tool_call(render_call(tool, tool["name"], args), [tool])
            self.assertEqual(call["arguments"], args)

    def test_plain_prose(self):
        self.assertIsNone(parse_tool_call("Done.", [BASH])[1])


class EndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reply, self.seen = "Hello world", []

        async def hub(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_str()
            await ws.send_str("{}" + RS)
            chat = json.loads((await ws.receive_str()).split(RS)[0])
            self.seen.append(chat["arguments"][0])
            msg = {"author": "bot", "messageId": "m", "text": self.reply[:3]}
            for arg in ({"messages": [msg]}, {"writeAtCursor": self.reply[3:]}):
                await ws.send_str(json.dumps({"type": 1, "target": "update", "arguments": [arg]}) + RS)
            await ws.send_str(json.dumps({"type": 2, "item": {"result": {"value": "Success"}}}) + RS)
            await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/hub/{who}", hub)
        self.hub = TestServer(app)
        await self.hub.start_server()
        claims = base64.urlsafe_b64encode(b'{"oid":"o","tid":"t"}').decode().rstrip("=")
        os.environ.update(M365_ACCESS_TOKEN=f"x.{claims}.y", M365_AGENT_ID="test-agent",
                          M365_WS_URL=f"ws://127.0.0.1:{self.hub.port}/hub")
        server.SESSIONS.clear()
        self.client = TestClient(TestServer(server.make_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.hub.close()

    async def post(self, path, body):
        r = await self.client.post(path, json=body)
        self.assertEqual(r.status, 200, await r.text())
        return await r.text()

    async def test_all_formats(self):
        ask = [{"role": "user", "content": "hi"}]
        out = json.loads(await self.post("/v1/chat/completions", {"messages": ask}))
        self.assertEqual(out["choices"][0]["message"]["content"], "Hello world")
        self.assertIn("[DONE]", await self.post("/v1/chat/completions", {"messages": ask, "stream": True}))
        self.assertIn("message_stop", await self.post("/v1/messages", {"messages": ask, "stream": True}))
        self.assertIn("response.completed", await self.post("/v1/responses", {"input": "hi", "stream": True}))

    async def test_tool_loop_reuses_conversation(self):
        self.reply = "```bash\nls\n```"
        tools = [{"type": "function", "function": BASH}]
        msgs = [{"role": "user", "content": "list files"}]
        out = json.loads(await self.post("/v1/chat/completions", {"model": "gpt-5.5", "messages": msgs, "tools": tools}))
        message = out["choices"][0]["message"]
        call = message["tool_calls"][0]
        msgs += [message, {"role": "tool", "tool_call_id": call["id"], "content": "a.txt"}]
        self.reply = "One file."
        await self.post("/v1/chat/completions", {"model": "gpt-5.5", "messages": msgs, "tools": tools})
        first, second = self.seen
        self.assertEqual(first["sessionId"], second["sessionId"])
        self.assertFalse(second["isStartOfSession"])
        self.assertNotIn("<tools>", second["message"]["text"])
        self.assertIn("a.txt", second["message"]["text"])


if __name__ == "__main__":
    unittest.main()
