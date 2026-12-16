"""Loopback server controlled by a launch-specific local stop file."""

import asyncio
from pathlib import Path
import re
import sys

import uvicorn

from ai_council.web import create_app


async def _watch_launch(server, ready_file, stop_file):
    ready = False
    while True:
        if stop_file.is_file():
            server.should_exit = True
            return
        if server.started and not ready:
            ready_file.touch(exist_ok=False)
            ready = True
        await asyncio.sleep(0.15)


async def _serve(token):
    root = Path(__file__).resolve().parents[1]
    runtime = root / ".council-local" / "windows"
    ready_file, stop_file = (runtime / f"{token}.{suffix}" for suffix in ("ready", "stop"))
    server = uvicorn.Server(uvicorn.Config(
        create_app(), host="127.0.0.1", port=8765, access_log=False, proxy_headers=False,
        timeout_graceful_shutdown=5,
    ))
    watcher = asyncio.create_task(_watch_launch(server, ready_file, stop_file))
    try:
        await server.serve()
        if watcher.done():
            watcher.result()
        return 0 if server.started else 1
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def main():
    if len(sys.argv) != 2 or not re.fullmatch(r"[0-9a-f]{32}", sys.argv[1]):
        raise SystemExit("A launch token is required.")
    raise SystemExit(asyncio.run(_serve(sys.argv[1])))


if __name__ == "__main__":
    main()
