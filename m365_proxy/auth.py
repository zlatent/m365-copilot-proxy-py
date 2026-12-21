"""Entra ID sign-in via MSAL, with a cache under ~/.config/opencode-m365."""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import struct
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import msal

log = logging.getLogger("auth")

CLIENT_ID = "c0ab8ce9-e9a0-42e7-b064-33d422df41f1"
AUTHORITY = "https://login.microsoftonline.com/common"
REDIRECT_URI = "https://login.microsoftonline.com/common/oauth2/nativeclient"
SCOPES = [
    "https://substrate.office.com/sydney/M365Chat.Read",
    "https://substrate.office.com/sydney/sydney.readwrite",
]
CONFIG_DIR = Path.home() / ".config" / "opencode-m365"


def cache_file() -> Path:
    return Path(os.getenv("M365_CACHE_FILE") or CONFIG_DIR / "msal-cache.json")


def write_private(path: Path, text: str) -> None:
    """Atomic write, readable by the owner only."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def _app():
    cache = msal.SerializableTokenCache()
    if cache_file().exists():
        cache.deserialize(cache_file().read_text())
    return msal.PublicClientApplication(CLIENT_ID, authority=AUTHORITY, token_cache=cache), cache


def _save(cache) -> None:
    if cache.has_state_changed:
        write_private(cache_file(), cache.serialize())


def silent_token(scopes=SCOPES) -> str | None:
    if os.getenv("M365_ACCESS_TOKEN") and scopes == SCOPES:
        return os.environ["M365_ACCESS_TOKEN"]
    app, cache = _app()
    accounts = app.get_accounts()
    if not accounts:
        return None
    result = app.acquire_token_silent(scopes, account=accounts[0])
    _save(cache)
    return result.get("access_token") if result else None


def _finish(app, cache, flow, redirected_url: str) -> str:
    query = {k: v[0] for k, v in parse_qs(urlparse(redirected_url).query).items()}
    result = app.acquire_token_by_auth_code_flow(flow, query)
    if "access_token" not in result:
        raise RuntimeError(result.get("error_description") or result.get("error") or "login failed")
    _save(cache)
    return result["access_token"]


def manual_login(scopes) -> str:
    app, cache = _app()
    flow = app.initiate_auth_code_flow(scopes, redirect_uri=REDIRECT_URI)
    print("Open this URL, sign in, then paste the final address (it contains ?code=...):\n")
    print(flow["auth_uri"], "\n")
    return _finish(app, cache, flow, input("URL: ").strip())


def totp(secret: str, now: float | None = None) -> str:
    s = secret.replace(" ", "").upper()
    key = base64.b32decode(s + "=" * (-len(s) % 8))
    digest = hmac.new(key, struct.pack(">Q", int((now or time.time()) // 30)), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    return str((struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF) % 1_000_000).zfill(6)


def load_secrets() -> dict | None:
    path = Path(os.getenv("M365_SECRETS_FILE") or CONFIG_DIR / "secrets.json")
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


async def _drive(page, creds) -> None:
    """Fill in Microsoft's sign-in pages (email, password, TOTP)."""
    done = set()
    while True:
        steps = [
            ("email", "input[name=loginfmt]", creds.get("email")),
            ("password", "input[name=passwd]", creds.get("password")),
            ("otp", "input[name=otc]", None),
        ]
        for name, selector, value in steps:
            box = page.locator(selector)
            if name not in done and await box.is_visible():
                if name == "otp":
                    value = totp(creds["mfaSecret"]) if creds.get("mfaSecret") else None
                if value:
                    await box.fill(value)
                    await box.press("Enter")
                    done.add(name)
        stay = page.locator("#KmsiCheckboxField")
        if await stay.is_visible():
            await page.locator("#idSIButton9").click()
        await asyncio.sleep(1)


async def browser_login(scopes, headless: bool = False) -> str:
    """Uses stored secrets if present; otherwise you sign in by hand."""
    try:
        from playwright.async_api import async_playwright
    except ImportError as e:
        raise RuntimeError("pip install 'm365-copilot-proxy[browser]' && playwright install chromium") from e
    app, cache = _app()
    flow = app.initiate_auth_code_flow(scopes, redirect_uri=REDIRECT_URI)
    creds = load_secrets()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=headless)
        page = await browser.new_page()
        got: asyncio.Future = asyncio.get_running_loop().create_future()

        def on_request(req):
            if req.url.startswith(REDIRECT_URI + "?") and not got.done():
                got.set_result(req.url)

        page.on("request", on_request)
        await page.goto(flow["auth_uri"])
        driver = asyncio.create_task(_drive(page, creds)) if creds else None
        try:
            url = await asyncio.wait_for(got, 300 if not headless else 60)
        finally:
            if driver:
                driver.cancel()
            await browser.close()
    return _finish(app, cache, flow, url)


async def get_token(scopes=SCOPES) -> str:
    token = await asyncio.to_thread(silent_token, scopes)
    if token:
        return token
    if load_secrets():
        return await browser_login(scopes, headless=True)
    raise RuntimeError("Not signed in. Run: m365-proxy login")


def decode_jwt(token: str) -> dict:
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
