"""Tool calling emulated with Markdown fences."""
import json
import re
import uuid

BODY_PARAMS = ("command", "cmd", "script", "content", "contents", "code", "patch", "input", "text", "body", "query", "prompt")
SHELL_NAME = re.compile(r"^(bash|sh|shell|zsh|run|exec|execute|command|cmd|terminal|run_command|run_terminal_cmd|"
                        r"execute_command|execute_bash|shell_exec|system|exec_command|shell_command)$", re.I)
SHELL_LANGS = {"bash", "sh", "shell", "zsh", "console"}
OLD_KEYS = ("old", "search", "find", "old_str", "old_string", "oldText")
NEW_KEYS = ("new", "replace", "replacement", "new_str", "new_string", "newText")
EDIT = re.compile(r"^<{5,} SEARCH\n(.*?)\n?^={5,}\n(.*?)\n?^>{5,} REPLACE\s*$", re.S | re.M)


def spec(tool: dict) -> dict:
    schema = tool.get("parameters") or {}
    props = schema.get("properties") or {}
    old = next((k for k in OLD_KEYS if k in props), None)
    new = next((k for k in NEW_KEYS if k in props), None)
    body = None if old and new else next((k for k in BODY_PARAMS if k in props), None)
    return {"name": tool["name"], "props": props, "body": body, "edit": (old, new) if old and new else None,
            "required": schema.get("required") or [], "description": tool.get("description", "")}


def shell_tool(tools: list[dict]) -> dict | None:
    return next((t for t in tools if SHELL_NAME.match(t["name"])), None)


def render_call(tool: dict | None, name: str, args: dict) -> str:
    s = spec(tool or {"name": name, "parameters": {"properties": dict.fromkeys(args, {})}})
    lines, body = [], None
    skip = set(s["edit"] or ()) | {s["body"]}
    for k, v in args.items():
        if k not in skip:
            lines.append(f"{k}: {v if isinstance(v, str) else json.dumps(v)}")
    if s["edit"]:
        old, new = s["edit"]
        body = f"<<<<<<< SEARCH\n{args.get(old, '')}\n=======\n{args.get(new, '')}\n>>>>>>> REPLACE"
    elif s["body"] in args:
        v = args[s["body"]]
        body = v if isinstance(v, str) else json.dumps(v)
    if body is not None:
        lines += ([""] if lines else []) + [body]
    inner = "\n".join(lines)
    ticks = "```"
    while ticks in inner:
        ticks += "`"
    return f"{ticks}{name}\n{inner}\n{ticks}"


def tools_block(tools: list[dict]) -> str:
    out = []
    for t in tools:
        s = spec(t)
        args = {k: f"<{p.get('type', 'string')}{', required' if k in s['required'] else ', optional'}"
                   f"{': ' + p['description'] if p.get('description') else ''}>" for k, p in s["props"].items()}
        out.append(f"{s['name']} - {s['description']}\n{render_call(t, s['name'], args)}")
    return "<tools>\n" + "\n\n".join(out) + "\n</tools>"


def framing(tools: list[dict], tool_choice=None) -> str:
    text = (
        "Your output is parsed by a program that executes tool calls and returns real results in "
        "<tool_response> blocks.\nTo call a tool, output ONLY one fenced code block whose info-string is the "
        "tool name, with 'key: value' header lines, a blank line, then the body argument if there is one.\n"
        "One call per turn, then stop. Never invent results or claim an action without a <tool_response>. "
        "Write prose only when the task is finished or no tool can help."
    )
    if sh := shell_tool(tools):
        text += (f"\nYou have a real shell (the `{sh['name']}` tool). To act, write ONE ```bash block that does "
                 "the whole step; it is executed for real. Look at files with commands instead of asking for them.")
    if tool_choice in ("required", "any"):
        text += "\nYou MUST call a tool in this reply."
    elif isinstance(tool_choice, str) and tool_choice not in ("auto", "none"):
        text += f"\nYou MUST call the `{tool_choice}` tool in this reply."
    return f"{text}\n\n{tools_block(tools)}"


def format_prompt(messages: list[dict], tools: list[dict], tool_choice=None, include_framing=True) -> str:
    """messages use the internal shape: role, content, tool_calls, name."""
    by_name = {t["name"]: t for t in tools}
    parts = []
    if tools and tool_choice != "none":
        if include_framing:
            parts.append(f"<harness_instructions>\n{framing(tools, tool_choice)}\n</harness_instructions>")
    for m in messages:
        role, content = m["role"], m.get("content") or ""
        if role == "tool":
            parts.append(f'<tool_response name="{m.get("name", "")}">\n{content}\n</tool_response>')
        elif role == "assistant":
            calls = [render_call(by_name.get(c["name"]), c["name"], c["arguments"]) for c in m.get("tool_calls", [])]
            parts.append("<assistant>\n" + "\n".join(filter(None, [content, *calls])) + "\n</assistant>")
        else:
            tag = "harness_system_prompt" if role == "system" else role
            parts.append(f"<{tag}>\n{content}\n</{tag}>")
    return "\n\n".join(parts)


def _coerce(value: str, schema: dict):
    if schema.get("type") in ("integer", "number", "boolean", "array", "object"):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _build_args(s: dict, lines: list[str]) -> dict | None:
    args, i = {}, 0
    scalars = [k for k in s["props"] if k != s["body"] and not (s["edit"] and k in s["edit"])]
    while i < len(lines):
        m = re.match(r"^([A-Za-z_][\w-]*):[ \t]?(.*)$", lines[i])
        if not m or m[1] not in scalars or m[1] in args:
            break
        args[m[1]] = _coerce(m[2], s["props"][m[1]])
        i += 1
    if i and i < len(lines) and not lines[i].strip():
        i += 1
    body = "\n".join(lines[i:])
    if s["edit"]:
        edit = EDIT.search(body)
        if not edit:
            return None
        args[s["edit"][0]], args[s["edit"][1]] = edit[1], edit[2]
    elif s["body"] and body:
        args[s["body"]] = _coerce(body, s["props"][s["body"]])
    return args if all(k in args for k in s["required"]) else None


def parse_tool_call(text: str, tools: list[dict]) -> tuple[str, dict | None]:
    """Returns (text before the call, first tool call or None)."""
    by_name = {t["name"]: t for t in tools}
    lines = text.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        opener = re.match(r"^\s*(`{3,}|~{3,})\s*([\w.:/-]*)\s*$", lines[i])
        if not opener:
            i += 1
            continue
        ticks, lang = opener[1], opener[2]
        depth, end = 0, None
        for j in range(i + 1, len(lines)):
            f = re.match(rf"^\s*{ticks[0]}{{{len(ticks)},}}\s*(\S*)\s*$", lines[j])
            if not f:
                continue
            if f[1]:
                depth += 1
            elif depth:
                depth -= 1
            else:
                end = j
                break
        if end is None:  # an inner fence confused the depth count: take the last bare closer
            end = next((j for j in range(len(lines) - 1, i, -1) if lines[j].strip() == ticks), None)
        if end is None:
            break
        tool = by_name.get(lang) or (shell_tool(tools) if lang.lower() in SHELL_LANGS else None)
        if tool:
            s = spec(tool)
            if lang not in by_name and s["body"]:  # plain shell block: all of it is the command
                args = {s["body"]: "\n".join(lines[i + 1:end])}
            else:
                args = _build_args(s, lines[i + 1:end])
            if args is not None:
                call = {"id": f"call_{uuid.uuid4().hex[:24]}", "name": tool["name"], "arguments": args}
                return "\n".join(lines[:i]).strip(), call
        i = end + 1
    return text, None
