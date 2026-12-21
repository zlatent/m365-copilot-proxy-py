# m365-copilot-proxy (Python port)

Port of https://github.com/cramt/m365-copilot-proxy (MIT, at commit efe1128).

    python3 -m venv .venv && . .venv/bin/activate
    pip install -e '.[browser]' && playwright install chromium
    m365-proxy login --browser      # or `m365-proxy login` and paste the redirect URL
    m365-proxy 4141

Base URL: `http://127.0.0.1:4141/v1` (Anthropic clients: `http://127.0.0.1:4141`).
Needs a work or school account with M365 Copilot Chat. The API it uses is undocumented,
so check that your organisation allows this.

Optional headless sign-in: `~/.config/opencode-m365/secrets.json` with `email`,
`password`, `mfaSecret` (chmod 600).

Env: `M365_PROXY_API_KEY`, `M365_AGENT_ID`, `M365_FORCE_AGENT`, `M365_SCENARIO`,
`M365_LICENSE_TYPE`, `M365_NO_CODE_INTERPRETER`, `M365_IDLE_TIMEOUT`, `M365_ACCESS_TOKEN`.

## Ported
ChatHub WebSocket protocol, MSAL sign-in, Copilot Studio tool agent, model/tone routing,
fenced tool calling, conversation reuse, `/v1/chat/completions`, `/v1/messages`
(+ count_tokens), `/v1/responses`, `/v1/models`, `/health`.

## Not ported or simplified
- StreamHub transport (so `claude-auto` goes through ChatHub and may not work), Aether runtime
- Image input/generation, file upload, native actions, citations
- Turn budget, priority-access fallback, backoff, forced re-auth, agent recovery
- Retries for refusals, confabulation or malformed tool blocks
- Tool-call parser and prompt framing are much simpler than upstream
- Selenium/WAM/client-certificate login, OpenClaw plugin, Nix module
- Responses streaming sends each item whole at the end of the turn

## Tests
    python -m unittest discover -s tests

Tests use a fake ChatHub. Nothing here has been run against real Microsoft services.
