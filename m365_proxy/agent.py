"""Creates/publishes the Copilot Studio agent that makes tool calling work."""
import hashlib
import json
import logging
import os

import aiohttp

from . import auth

log = logging.getLogger("agent")

INSTRUCTIONS = """You are the execution core of an automated agent. Your output is parsed by a program.

When the incoming message contains a <tools> block, you are in execution mode. To act, output ONLY a single Markdown code fence whose info-string is the tool name — nothing before or after. A fenced block is an ACTION the runtime executes immediately against a live system; it is never an example or illustration:
```<tool_name>
<one "key: value" header line per scalar argument>

<the body argument, if the tool defines one>
```
The runtime returns the real result in a <tool_response> block — treat it as ground truth. Emit exactly one fenced tool call per turn, then stop and wait for the <tool_response>. The info-string and header keys must match the provided tool definitions exactly.

When the message has no <tools> block, respond normally as a helpful assistant in natural language."""

API = "copilotstudio/minimalBots/api"
VER = "api-version=2022-03-01-preview"
ICON = ("iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAIAAADYYG7QAAAAB3RJTUUH6AMbAAAoLbOJEAAAABl0RVh0Q29tbWVudABDcmVhdGVkIHdpdGggR0lN"
        "UFeBDhcAAAAoSURBVFjD7cExAQAAAMKg9U9tDB+gAAAAAAAAAAAAAAAAAAAAAAAA/BgwMAAB/0LuMgAAAABJRU5ErkJggg==")


def env_url(name: str) -> str:
    prefix = "default" if name.lower().startswith("default-") else ""
    eid = (name[8:] if prefix else name).replace("-", "").lower()
    return f"https://{prefix}{eid[:-2]}.{eid[-2:]}.environment.api.powerplatform.com"


def _bot_body(name: str) -> dict:
    zero = "00000000-0000-0000-0000-000000000000"
    caps = ("codeInterpreter generateImages webBrowsing searchOneDriveAndSharePoint searchTeams "
            "searchMeetings searchEmails searchPeople").split()
    component = {
        "diagnostics": [], "displayName": name, "id": zero, "$kind": "GptComponent",
        "schemaName": f"{zero}.gpt.default", "description": "Auto-created agent for tool calling",
        "metadata": {
            "$kind": "GptComponentMetadata", "tools": [], "conversationStarters": [], "diagnostics": [],
            "instructions": {"$kind": "TemplateLine", "diagnostics": [], "segments": [
                {"$kind": "TextSegment", "value": INSTRUCTIONS, "diagnostics": []}]},
            "knowledgeSources": {"$kind": "SearchAllKnowledgeSources", "diagnostics": []},
            "gptCapabilities": {"$kind": "GptCapabilities", "diagnostics": [], **{c: False for c in caps}},
            "aISettings": {"$kind": "AISettings", "diagnostics": [], "useModelKnowledge": True},
        },
    }
    lists = ("cloudFlowDefinitionChanges connectorDefinitionChanges environmentVariableChanges "
             "connectionReferenceChanges aIPluginOperationChanges componentCollectionChanges "
             "dataverseTableSearchChanges dataverseTableSearchEntityConfigurationChanges "
             "dataverseTableSearchGlossaryConfigurationChanges dataverseTableSearchEntityColumnSynonymChanges "
             "aIModelChanges connectedAgentDefinitionChanges").split()
    return {
        "botComponentChanges": [{"component": component, "$kind": "BotComponentInsert"}],
        **{k: [] for k in lists},
        "bot": {"$kind": "BotEntity", "authorizedSecurityGroupIds": [], "supportedLanguages": [],
                "diagnostics": [], "displayName": name, "language": 1033, "schemaName": zero,
                "template": "gpt-1.1.0", "iconBase64": ICON},
    }


async def get_or_create_agent() -> str | None:
    if os.getenv("M365_AGENT_ID"):
        return os.environ["M365_AGENT_ID"]
    digest = hashlib.sha256(INSTRUCTIONS.encode()).hexdigest()[:8]
    cache = auth.CONFIG_DIR / "agent-id.json"
    try:
        data = json.loads(cache.read_text())
        if data.get("instructionsHash") == digest:
            return data["agentId"]
    except (OSError, ValueError, KeyError):
        pass
    try:
        bap = await auth.get_token(["https://api.bap.microsoft.com/.default"])
        pp = await auth.get_token(["https://api.powerplatform.com/.default"])
        headers = {"Authorization": f"Bearer {pp}", "x-ms-user-agent": "PVA-Portal/1.0.0 (Web; ReactNative: false)"}
        # ssl=False: corporate TLS interception breaks cert verification.
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False), raise_for_status=True) as http:
            url = ("https://api.bap.microsoft.com/providers/Microsoft.BusinessAppPlatform/environments/"
                   "~default?api-version=2023-06-01")
            async with http.get(url, headers={"Authorization": f"Bearer {bap}"}) as r:
                base = env_url((await r.json())["name"])
            name = f"m365-tool-agent-{digest}"
            async with http.get(f"{base}/{API}?{VER}", headers=headers) as r:
                bots = await r.json()
            bot_id = next((b["botId"] for b in bots if b.get("shortBotName") == name), None)
            if not bot_id:
                async with http.post(f"{base}/{API}?{VER}", headers=headers, json=_bot_body(name)) as r:
                    bot = (await r.json())["bot"]
                    bot_id = bot.get("schemaName") or bot.get("cdsBotId")
            async with http.post(f"{base}/{API}/{bot_id}/publish?{VER}", headers=headers) as r:
                title = (await r.json())["TitleId"]
    except Exception as e:  # tenant policy may forbid agents; continue without
        log.warning("Tool agent unavailable: %s", e)
        return None
    agent_id = f"{title}.{bot_id}.gpt.default"
    auth.write_private(cache, json.dumps({"agentId": agent_id, "botId": bot_id, "instructionsHash": digest}))
    return agent_id
