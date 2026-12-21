"""SignalR-over-WebSocket client for M365 Copilot's ChatHub."""
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from urllib.parse import urlencode

import aiohttp

from . import auth, models

log = logging.getLogger("copilot")
RS = "\x1e"

VARIANTS = ",".join("""EnableMcpServerWidgets feature.EnableMcpServerWidgets feature.EnableLuForChatCIQ
feature.enableChatCIQPlugin EnableRequestPlugins feature.EnableSensitivityLabels EnableUnsupportedUrlDetector
feature.IsCustomEngineCopilotEnabled feature.bizchatfluxv3 feature.enablechatpages feature.enableCodeCanvas
feature.turnOnWorkTabRecommendation turnOffWorkTabUpsellFromClient feature.turnOnDARecommendation
feature.IsStreamingModeInChatRequestEnabled IncludeSourceAttributionsConcise SkipPublishEmptyMessage
feature.EnableDeduplicatingSourceAttributions Enable3PActionProgressMessages feature.enableClientWebRtc
feature.EnableMeetingRecapOfSeriesMeetingWithCiq feature.EnableReferencesListCompleteSignal
feature.StorageMessageSplitDisabled""".split())

MESSAGE_TYPES = """Chat Suggestion InternalSearchQuery Disengaged InternalLoaderMessage Progress
RenderCardRequest SemanticSerp GenerateContentQuery SearchQuery ConfirmationCard DeveloperLogs
EndOfRequest ReferencesListComplete GeneratedCode""".split()

CODE_INTERPRETER = """cwc_code_interpreter cwc_code_interpreter_amsfix cwc_code_interpreter_citation_fix
code_interpreter_interactive_charts code_interpreter_matplotlib_patching""".split()


class CopilotError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


class TextComposer:
    """Rebuilds the answer from full snapshots and writeAtCursor deltas."""

    def __init__(self):
        self.texts: dict[str, str] = {}
        self.target: str | None = None

    def snapshot(self, key: str, text: str):
        if self.target is None:
            self.target = key
        if not self.texts.get(key, "").startswith(text):  # ignore stale, shorter repeats
            self.texts[key] = text

    def delta(self, text: str):
        key = self.target or ""
        self.texts[key] = self.texts.get(key, "") + text

    def restart(self, key: str, text: str):
        self.target = key
        self.texts[key] = text

    @property
    def text(self) -> str:
        return "\n\n".join(t for t in self.texts.values() if t)


class Conversation:
    """One server-side M365 conversation. The socket reconnects each turn."""

    def __init__(self, model: str, agent_id: str | None = None):
        self.model = model
        self.agent_id = agent_id
        self.session_id = str(uuid.uuid4())
        self.conversation_id = str(uuid.uuid4())
        self.started = False

    def _url(self, token: str, request_id: str) -> str:
        claims = auth.decode_jwt(token)
        scenario, license_type = models.routing(self.model)
        query = urlencode({
            "chatsessionid": request_id, "clientrequestid": request_id, "X-SessionId": self.session_id,
            "ConversationId": self.conversation_id, "access_token": token, "variants": VARIANTS,
            "source": '"officeweb"', "product": "Office", "agentHost": "Bizchat.FullScreen",
            "licenseType": license_type, "agent": "web", "scenario": scenario,
        })
        base = os.getenv("M365_WS_URL", "wss://substrate.office.com/m365Copilot/Chathub")
        return f"{base}/{claims['oid']}@{claims['tid']}?{query}"

    def _args(self, text: str, request_id: str, effort: str | None) -> dict:
        tone = models.tone_for(self.model)
        args = {
            "source": "officeweb", "clientCorrelationId": request_id, "sessionId": self.session_id,
            "optionsSets": [] if self.agent_id or os.getenv("M365_NO_CODE_INTERPRETER") else CODE_INTERPRETER,
            "streamingMode": "ConciseWithPadding", "spokenTextMode": "None", "options": {},
            "extraExtensionParameters": {}, "allowedMessageTypes": MESSAGE_TYPES, "sliceIds": [],
            "threadLevelGptId": {"id": self.agent_id, "source": "MOS3"} if self.agent_id else {},
            "traceId": request_id, "isStartOfSession": not self.started,
            "clientInfo": {"clientPlatform": "mcmcopilot-web", "clientAppName": "Office",
                           "clientEntrypoint": "mcmcopilot-officeweb", "clientSessionId": self.session_id,
                           "clientAppType": "Web", "deviceOS": "Linux", "deviceType": "Desktop"},
            "message": {"author": "user", "inputMethod": "Keyboard", "text": text,
                        "entityAnnotationTypes": ["People", "File", "Event", "Email", "TeamsMessage"],
                        "requestId": request_id, "locale": "en-us", "messageType": "Chat",
                        "experienceType": "Default", "adaptiveCards": [], "clientPreferences": {}},
            "isSbsSupported": True, "tone": tone, "renderReferencesBehindEOS": True,
            "disconnectBehavior": "continue",
        }
        if level := models.thinking_level(tone, effort):
            args["thinkingLevel"] = level
        if self.agent_id:
            args["gpts"] = [{"id": self.agent_id, "source": "MOS3", "version": "1.0.0", "clientOverrides": {
                "capabilities": [], "deepResearchModels@odata.type": "Collection(String)"}}]
        else:
            args["plugins"] = [{"Id": "BingWebSearch", "Source": "BuiltIn"}]
        return args

    async def chat(self, text: str, effort: str | None = None):
        """Yields ("reasoning", delta) and ("text", full_text_so_far)."""
        token = await auth.get_token()
        request_id = str(uuid.uuid4())
        headers = {
            "Origin": "https://m365.cloud.microsoft", "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:148.0) Gecko/20100101 Firefox/148.0",
            "X-RoutingParameter-SessionKey": self.conversation_id,
        }
        timeout = float(os.getenv("M365_IDLE_TIMEOUT", "180"))
        composer, thoughts, last = TextComposer(), {}, ""
        try:
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(self._url(token, request_id), headers=headers, max_msg_size=0) as ws:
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
                                chat = {"arguments": [self._args(text, request_id, effort)],
                                        "invocationId": "0", "target": "chat", "type": 4}
                                now = datetime.now(timezone.utc).isoformat()
                                stamps = dict.fromkeys(("ConnectionStart", "UserInputStart",
                                                        "ConnectionEstablished", "UserInputSubmit"), now)
                                metrics = {"arguments": [{"Timestamps": stamps}], "target": "Metrics", "type": 1}
                                await ws.send_str(json.dumps(chat) + RS + json.dumps(metrics) + RS)
                                sent = True
                                continue
                            kind = frame.get("type")
                            if kind == 6:
                                await ws.send_str(json.dumps({"type": 6}) + RS)
                            elif kind in (3, 7):
                                if frame.get("error"):
                                    raise CopilotError(f"Server error: {frame['error']}")
                                self._done(composer)
                                return
                            elif kind == 1 and frame.get("target") == "update":
                                for arg in frame.get("arguments", []):
                                    for thought in self._update(arg, composer, thoughts):
                                        yield "reasoning", thought
                                if composer.text != last:
                                    last = composer.text
                                    yield "text", last
                            elif kind == 2:
                                item = frame.get("item") or {}
                                result = item.get("result") or {}
                                if result.get("value") == "Throttled":
                                    raise CopilotError("M365 Copilot throttled this request", 429)
                                for m in item.get("messages", []):
                                    if m.get("messageType") == "Disengaged":
                                        raise CopilotError("M365 Copilot disengaged (content filter)", 400)
                                if not composer.text:
                                    # Fall back to the final item when nothing streamed.
                                    for m in item.get("messages", []):
                                        if m.get("author") == "bot" and not m.get("messageType") and m.get("text"):
                                            composer.snapshot(m.get("messageId", ""), m["text"])
                                    if composer.text:
                                        yield "text", composer.text
                                    elif result.get("value") not in (None, "Success"):
                                        raise CopilotError(result.get("message") or result["value"])
                                self._done(composer)
                                return
        except TimeoutError as e:
            raise CopilotError("Timed out waiting for Copilot", 504) from e
        except aiohttp.ClientError as e:
            # Don't echo the exception: the URL carries the access token.
            raise CopilotError(f"WebSocket failed: {type(e).__name__} {getattr(e, 'status', '')}") from None

    def _done(self, composer):
        if not composer.text:
            raise CopilotError("Empty response from Copilot")
        self.started = True

    def _update(self, arg: dict, composer: TextComposer, thoughts: dict):
        if isinstance(arg.get("writeAtCursor"), str):
            composer.delta(arg["writeAtCursor"])
            return
        cursor = (arg.get("cursor") or {}).get("j", "")
        cursor_id = cursor[3:].split("'")[0] if cursor.startswith("$['") else None
        if cursor_id:
            composer.target = cursor_id
        for m in arg.get("messages") or []:
            if m.get("messageType") == "Disengaged":
                raise CopilotError("M365 Copilot disengaged (content filter)", 400)
            if m.get("author") != "bot":
                continue
            mid, text = m.get("messageId", ""), m.get("text")
            if m.get("contentOrigin") == "ChainOfThoughtSummary" and isinstance(text, str):
                old = thoughts.get(mid, "")
                if text.startswith(old) and len(text) > len(old):
                    thoughts[mid] = text
                    yield text[len(old):]
            if m.get("messageType") or not isinstance(text, str):
                continue
            if cursor_id == mid and text == "":
                composer.restart(mid, "")
            elif text:
                composer.snapshot(mid, text)
