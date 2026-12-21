"""Creality's own LAN websocket on the K2 (port 9999, what Creality Print uses).

It pushes a status dict (real layer numbers, time left, error codes, timelapse settings)
and answers {"method": "get", "params": {"reqX": 1}} requests. Timelapse videos are then
served over plain HTTP at http://<host>/downloads/video/<videoname>.
"""

import asyncio
import json

import websockets

CREALITY_ERRORS = (OSError, TimeoutError, RuntimeError, ValueError, websockets.WebSocketException)
"""What talking to the Creality websocket can raise; callers treat it as optional."""


async def creality(host: str, request: str | None = None, listen: float = 3.0) -> dict:
    """Collect the pushed status for `listen` seconds, after sending `request` if given."""
    if not host:
        raise RuntimeError("K2_HOST is not set")
    state: dict = {}
    async with websockets.connect(f"ws://{host}:9999", open_timeout=10, max_size=None) as ws:
        if request:
            await ws.send(json.dumps({"method": "get", "params": {request: 1}}))
        loop = asyncio.get_running_loop()
        end = loop.time() + listen
        while (left := end - loop.time()) > 0:
            try:
                raw = await asyncio.wait_for(ws.recv(), left)
            except TimeoutError:
                break
            try:
                state.update(json.loads(raw))
            except (ValueError, TypeError):
                continue
    return state


async def creality_set(host: str, **params) -> dict:
    """Send {"method": "set", "params": {...}} and return the pushed status ~2 s later."""
    async with websockets.connect(f"ws://{host}:9999", open_timeout=10, max_size=None) as ws:
        await ws.send(json.dumps({"method": "set", "params": params}))
    await asyncio.sleep(1)
    return await creality(host, listen=2)
