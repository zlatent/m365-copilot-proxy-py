"""HTTP API: OpenAI chat completions and Responses, Anthropic Messages."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from collections import OrderedDict

from aiohttp import web

from . import agent, models
from .copilot import Conversation, CopilotError
from .tools import format_prompt, parse_tool_call

log = logging.getLogger("server")
SESSIONS: "OrderedDict[str, Conversation]" = OrderedDict()
MAX_SESSIONS = 200


# ---------- request normalisation ----------

def flatten(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    out = []
    for part in content:
        if part.get("type") in ("text", "input_text", "output_text"):
            out.append(part.get("text", ""))
        elif part.get("type") in ("image", "image_url", "input_image", "document", "file"):
            raise web.HTTPBadRequest(text="Image and file input are not supported by this port")
    return "\n".join(out)


def jargs(raw) -> dict:
    try:
        value = json.loads(raw or "{}") if isinstance(raw, str) else (raw or {})
    except ValueError:
        return {"input": raw}
    return value if isinstance(value, dict) else {"input": value}


def from_openai(body):
    msgs, names = [], {}
    for m in body.get("messages", []):
        role = "system" if m["role"] == "developer" else m["role"]
        item = {"role": role, "content": flatten(m.get("content"))}
        if m.get("tool_calls"):
            item["tool_calls"] = [{"name": c["function"]["name"], "arguments": jargs(c["function"].get("arguments"))}
                                  for c in m["tool_calls"]]
            names.update({c["id"]: c["function"]["name"] for c in m["tool_calls"]})
        if role == "tool":
            item["name"] = names.get(m.get("tool_call_id"), m.get("name", ""))
        msgs.append(item)
    tools = [t["function"] for t in body.get("tools") or [] if t.get("type") == "function"]
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        choice = choice.get("function", {}).get("name")
    return msgs, tools, choice


def from_anthropic(body):
    msgs, names = [], {}
    if body.get("system"):
        msgs.append({"role": "system", "content": flatten(body["system"])})
    for m in body.get("messages", []):
        content = m.get("content")
        if isinstance(content, str):
            msgs.append({"role": m["role"], "content": content})
            continue
        text, calls = [], []
        for b in content:
            if b["type"] == "tool_use":
                names[b["id"]] = b["name"]
                calls.append({"name": b["name"], "arguments": b.get("input", {})})
            elif b["type"] == "tool_result":
                msgs.append({"role": "tool", "name": names.get(b.get("tool_use_id"), ""),
                             "content": ("ERROR: " if b.get("is_error") else "") + flatten(b.get("content"))})
            elif b["type"] not in ("thinking", "redacted_thinking"):
                text.append(b)
        if text or calls:
            item = {"role": m["role"], "content": flatten(text)}
            if calls:
                item["tool_calls"] = calls
            msgs.append(item)
    tools = [{"name": t["name"], "description": t.get("description", ""), "parameters": t.get("input_schema", {})}
             for t in body.get("tools") or [] if "input_schema" in t]
    c = body.get("tool_choice") or {}
    choice = c.get("name") if c.get("type") == "tool" else c.get("type")
    return msgs, tools, choice


def from_responses(body):
    msgs, names = [], {}
    if body.get("instructions"):
        msgs.append({"role": "system", "content": body["instructions"]})
    items = body.get("input", [])
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    for it in items:
        kind = it.get("type", "message")
        if kind == "message":
            role = "system" if it["role"] == "developer" else it["role"]
            msgs.append({"role": role, "content": flatten(it.get("content"))})
        elif kind == "function_call":
            names[it["call_id"]] = it["name"]
            msgs.append({"role": "assistant", "content": "",
                         "tool_calls": [{"name": it["name"], "arguments": jargs(it.get("arguments"))}]})
        elif kind == "function_call_output":
            out = it.get("output", "")
            msgs.append({"role": "tool", "name": names.get(it["call_id"], ""),
                         "content": out if isinstance(out, str) else flatten(out)})
    tools = [t for t in body.get("tools") or [] if t.get("type") == "function"]
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        choice = choice.get("name")
    return msgs, tools, choice


# ---------- one turn ----------

def fingerprint(model, tools, messages) -> str:
    # Assistant text is left out: clients may trim or reformat our reply.
    stable = [(m["role"], "" if m["role"] == "assistant" else m.get("content")) for m in messages]
    blob = json.dumps([model, tools, stable], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


async def turn(model, messages, tools, choice, effort):
    """Yields ("reasoning", d), ("text", d), then ("done", {text, call, prompt})."""
    # Reuse the M365 conversation when this request extends one we served.
    conv, start = None, 0
    for i in range(len(messages) - 1, 0, -1):
        if messages[i]["role"] == "assistant":
            conv = SESSIONS.pop(fingerprint(model, tools, messages[:i]), None)  # pop = exclusive use
            start = i + 1
            break
    if conv is None or start >= len(messages):
        agent_id = await agent.get_or_create_agent() if tools and models.uses_agent(model) else None
        conv, start = Conversation(model, agent_id), 0
    prompt = format_prompt(messages[start:], tools, choice, include_framing=not conv.started)

    live = not tools or choice == "none"  # with tools, hold text until we know it isn't a call
    sent, full = "", ""
    async for kind, value in conv.chat(prompt, effort):
        if kind == "reasoning":
            yield kind, value
            continue
        full = value
        if live and full.startswith(sent) and len(full) > len(sent):
            yield "text", full[len(sent):]
            sent = full

    content, call = (full, None) if live else parse_tool_call(full, tools)
    if not live and content:
        yield "text", content
    SESSIONS[fingerprint(model, tools, messages)] = conv
    while len(SESSIONS) > MAX_SESSIONS:
        SESSIONS.popitem(last=False)
    yield "done", {"text": content, "call": call, "prompt": prompt}


def tokens(text: str) -> int:
    return max(1, len(text) // 4)  # estimate: M365 reports no token counts


# ---------- response formats ----------

class SSE:
    def __init__(self, request):
        self.request = request
        request["sse"] = self
        self.response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})

    async def send(self, data, event=None):
        if not self.response.prepared:
            await self.response.prepare(self.request)
        head = f"event: {event}\n" if event else ""
        payload = data if isinstance(data, str) else json.dumps(data)
        await self.response.write(f"{head}data: {payload}\n\n".encode())


async def collect(events):
    reasoning, done = "", None
    async for kind, value in events:
        if kind == "reasoning":
            reasoning += value
        elif kind == "done":
            done = value
    return reasoning, done


def openai_call(call):
    return {"id": call["id"], "type": "function",
            "function": {"name": call["name"], "arguments": json.dumps(call["arguments"])}}


async def chat_completions(request, body):
    msgs, tools, choice = from_openai(body)
    model = body.get("model", "m365-copilot")
    events = turn(model, msgs, tools, choice, body.get("reasoning_effort"))
    base = {"id": f"chatcmpl-{uuid.uuid4().hex}", "created": int(time.time()), "model": model}

    def usage(d):
        p, c = tokens(d["prompt"]), tokens(d["text"] + json.dumps(d["call"] or ""))
        return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}

    if not body.get("stream"):
        reasoning, d = await collect(events)
        message = {"role": "assistant", "content": d["text"] or None}
        if reasoning:
            message["reasoning_content"] = reasoning
        if d["call"]:
            message["tool_calls"] = [openai_call(d["call"])]
        return web.json_response({**base, "object": "chat.completion", "usage": usage(d), "choices": [
            {"index": 0, "message": message, "finish_reason": "tool_calls" if d["call"] else "stop"}]})

    sse = SSE(request)

    async def chunk(delta, finish=None):
        await sse.send({**base, "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

    first = True
    async for kind, value in events:
        if first:
            await chunk({"role": "assistant"})
            first = False
        if kind == "reasoning":
            await chunk({"reasoning_content": value})
        elif kind == "text":
            await chunk({"content": value})
        else:
            if value["call"]:
                await chunk({"tool_calls": [{"index": 0, **openai_call(value["call"])}]})
            await chunk({}, "tool_calls" if value["call"] else "stop")
            if (body.get("stream_options") or {}).get("include_usage"):
                await sse.send({**base, "object": "chat.completion.chunk", "choices": [], "usage": usage(value)})
    await sse.send("[DONE]")
    return sse.response


async def anthropic_messages(request, body):
    msgs, tools, choice = from_anthropic(body)
    model = body.get("model", "claude")
    effort = (body.get("output_config") or {}).get("effort")
    events = turn(model, msgs, tools, choice, effort)
    message = {"id": f"msg_{uuid.uuid4().hex}", "type": "message", "role": "assistant", "model": model,
               "content": [], "stop_reason": None, "stop_sequence": None,
               "usage": {"input_tokens": 0, "output_tokens": 0}}

    def block(call):
        return {"type": "tool_use", "id": call["id"], "name": call["name"], "input": call["arguments"]}

    if not body.get("stream"):
        _, d = await collect(events)
        content = [{"type": "text", "text": d["text"]}] if d["text"] else []
        if d["call"]:
            content.append(block(d["call"]))
        message.update(content=content, stop_reason="tool_use" if d["call"] else "end_turn",
                       usage={"input_tokens": tokens(d["prompt"]), "output_tokens": tokens(d["text"])})
        return web.json_response(message)

    sse = SSE(request)

    async def emit(name, **data):
        await sse.send({"type": name, **data}, name)

    index, open_text, started = 0, False, False
    async for kind, value in events:
        if not started:
            await emit("message_start", message=message)
            started = True
        if kind == "text":
            if not open_text:
                await emit("content_block_start", index=index, content_block={"type": "text", "text": ""})
                open_text = True
            await emit("content_block_delta", index=index, delta={"type": "text_delta", "text": value})
        elif kind == "done":
            if open_text:
                await emit("content_block_stop", index=index)
                index += 1
            if call := value["call"]:
                await emit("content_block_start", index=index, content_block={**block(call), "input": {}})
                await emit("content_block_delta", index=index, delta={
                    "type": "input_json_delta", "partial_json": json.dumps(call["arguments"])})
                await emit("content_block_stop", index=index)
            await emit("message_delta", usage={"output_tokens": tokens(value["text"])},
                       delta={"stop_reason": "tool_use" if call else "end_turn", "stop_sequence": None})
            await emit("message_stop")
    return sse.response


async def responses(request, body):
    msgs, tools, choice = from_responses(body)
    model = body.get("model", "m365-copilot")
    effort = (body.get("reasoning") or {}).get("effort")
    events = turn(model, msgs, tools, choice, effort)
    resp = {"id": f"resp_{uuid.uuid4().hex}", "object": "response", "created_at": int(time.time()),
            "model": model, "status": "in_progress", "output": []}

    def finish(d):
        if d["text"]:
            resp["output"].append({"type": "message", "id": f"msg_{uuid.uuid4().hex}", "role": "assistant",
                                   "status": "completed", "content": [
                                       {"type": "output_text", "text": d["text"], "annotations": []}]})
        if call := d["call"]:
            resp["output"].append({"type": "function_call", "id": f"fc_{uuid.uuid4().hex}", "status": "completed",
                                   "call_id": call["id"], "name": call["name"],
                                   "arguments": json.dumps(call["arguments"])})
        i, o = tokens(d["prompt"]), tokens(d["text"])
        resp.update(status="completed", usage={"input_tokens": i, "output_tokens": o, "total_tokens": i + o})

    if not body.get("stream"):
        _, d = await collect(events)
        finish(d)
        return web.json_response(resp)

    sse, seq = SSE(request), 0

    async def emit(name, **data):
        nonlocal seq
        await sse.send({"type": name, "sequence_number": seq, **data}, name)
        seq += 1

    started = False
    async for kind, value in events:
        if not started:
            await emit("response.created", response=resp)
            started = True
        if kind != "done":
            continue
        # Items are emitted whole once the turn ends.
        finish(value)
        for n, item in enumerate(resp["output"]):
            await emit("response.output_item.added", output_index=n, item=item)
            if item["type"] == "message":
                await emit("response.output_text.delta", output_index=n, item_id=item["id"],
                           content_index=0, delta=item["content"][0]["text"])
            await emit("response.output_item.done", output_index=n, item=item)
        await emit("response.completed", response=resp)
    return sse.response


# ---------- app ----------

def error_response(status, message):
    return web.json_response({"type": "error", "error": {"type": "api_error", "message": message}}, status=status)


def endpoint(handler):
    async def wrapped(request):
        if request.content_type != "application/json":  # blocks cross-site form posts
            return error_response(415, "Content-Type must be application/json")
        try:
            body = await request.json()
            return await handler(request, body)
        except web.HTTPException as e:
            return error_response(e.status, e.text)
        except (ValueError, KeyError, TypeError) as e:
            status, message = 400, f"Bad request: {e!r}"
        except CopilotError as e:
            status, message = e.status, str(e)
        except (ConnectionResetError, asyncio.CancelledError):
            raise
        except Exception as e:
            log.exception("request failed")
            status, message = 500, str(e)
        if sse := request.get("sse"):
            if sse.response.prepared:
                await sse.send({"type": "error", "error": {"type": "api_error", "message": message}}, "error")
                return sse.response
        return error_response(status, message)
    return wrapped


@web.middleware
async def check_key(request, handler):
    key = os.getenv("M365_PROXY_API_KEY")
    if key and request.path != "/health":
        given = request.headers.get("x-api-key") or request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(given.encode(), key.encode()):
            return error_response(401, "Invalid API key")
    return await handler(request)


async def list_models(_):
    return web.json_response({"object": "list", "data": [
        {"id": m, "object": "model", "owned_by": "m365-copilot"} for m in models.TONES]})


async def count_tokens(_, body):
    msgs, tools, choice = from_anthropic(body)
    return web.json_response({"input_tokens": tokens(format_prompt(msgs, tools, choice))})


async def health(_):
    return web.json_response({"status": "ok"})


def make_app() -> web.Application:
    app = web.Application(middlewares=[check_key], client_max_size=16 * 1024 * 1024)
    app.router.add_get("/health", health)
    app.router.add_get("/v1/models", list_models)
    app.router.add_post("/v1/chat/completions", endpoint(chat_completions))
    app.router.add_post("/v1/messages", endpoint(anthropic_messages))
    app.router.add_post("/v1/messages/count_tokens", endpoint(count_tokens))
    app.router.add_post("/v1/responses", endpoint(responses))
    return app


def run(host: str, port: int) -> None:
    if host not in ("127.0.0.1", "localhost", "::1") and not os.getenv("M365_PROXY_API_KEY"):
        raise SystemExit("Set M365_PROXY_API_KEY before listening on a non-loopback address")
    web.run_app(make_app(), host=host, port=port)
