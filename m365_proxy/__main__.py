"""CLI: `m365-proxy [port]` serves; `m365-proxy login [--browser]` signs in."""
import argparse
import asyncio
import logging
import os

from . import auth
from .server import run


def main() -> None:
    p = argparse.ArgumentParser(prog="m365-proxy")
    p.add_argument("command", nargs="?", default="serve", help="serve (default), login, or a port number")
    p.add_argument("--port", type=int, default=int(os.getenv("PORT", "4141")))
    p.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    p.add_argument("--browser", action="store_true", help="login with a Playwright browser")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.command == "login":
        if a.browser:
            asyncio.run(auth.browser_login(auth.SCOPES))
        else:
            auth.manual_login(auth.SCOPES)
        print("Signed in; token cache saved.")
        return
    if a.command.isdigit():
        a.port = int(a.command)
    elif a.command != "serve":
        p.error(f"unknown command {a.command}")
    run(a.host, a.port)


if __name__ == "__main__":
    main()
