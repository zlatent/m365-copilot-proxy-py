"""SignalR turn driver: the wire mechanics of one ChatHub WebSocket exchange.

Owns handshake, 0x1E framing, ping echo, and terminal-frame dispatch. Content
frames (stream items and completion) are yielded to the caller in arrival
order; the caller (copilot.py) maps payloads to text, reasoning, and errors.
"""
import json
from datetime import datetime, timezone

import aiohttp

RS = "\x1e"

# Frame types on the wire (M365's variant of the SignalR JSON protocol).
INVOCATION = 4      # client -> server chat request
STREAM_ITEM = 1     # server -> client streamed updates (Metrics receipt too)
COMPLETION = 2      # server -> client final result item
TERMINAL = (3, 7)   # server-error / close: end of turn, no content to yield
PING = 6            # keepalive, echoed with {"type": 6}


class CopilotError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def metrics_frame() -> dict:
    now = datetime.now(timezone.utc).isoformat()
    stamps = dict.fromkeys(
        ("ConnectionStart", "UserInputStart", "ConnectionEstablished", "UserInputSubmit"), now)
    return {"arguments": [{"Timestamps": stamps}], "target": "Metrics", "type": STREAM_ITEM}


async def run_turn(ws, chat_frame: dict, timeout: float):
    """Drive one turn on an established websocket.

    Sends the protocol handshake, then chat + Metrics after the first server
    frame, echoes pings, and yields content frames. Raises CopilotError on
    handshake/server errors; returns normally when a terminal frame ends the
    turn.
    """
    await ws.send_str(json.dumps({"protocol": "json", "version": 1}) + RS)
    sent = False
    while True:
        msg = await ws.receive(timeout=timeout)
        if msg.type != aiohttp.WSMsgType.TEXT:
            raise CopilotError("Copilot closed the connection mid-turn")
        for raw in filter(None, msg.data.split(RS)):
            frame = json.loads(raw)
            if not sent:
                if frame.get("error"):
                    raise CopilotError(f"Handshake error: {frame['error']}")
                await ws.send_str(json.dumps(chat_frame) + RS + json.dumps(metrics_frame()) + RS)
                sent = True
                continue  # drop any further frames batched with the handshake ack
            kind = frame.get("type")
            if kind == PING:
                await ws.send_str(json.dumps({"type": PING}) + RS)
            elif kind in TERMINAL:
                if frame.get("error"):
                    raise CopilotError(f"Server error: {frame['error']}")
                return
            else:
                yield frame