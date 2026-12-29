"""Phone alerts for k2-mcp watch events through ntfy (https://ntfy.sh or a self-hosted server)."""

import asyncio
import os
import sys

import httpx

# note: ntfy priorities: 5 urgent (bypasses Do Not Disturb), 4 high, 3 default, 2 low
ALERTS = {
    "print error": (5, "rotating_light"),
    "printer error": (5, "rotating_light"),
    "lost contact": (5, "warning"),
    "klipper down": (5, "rotating_light"),
    "print paused": (4, "pause_button"),
    "print cancelled": (3, "x"),
    "print complete": (3, "white_check_mark"),
    "first layer done": (2, "ok"),
    # note: the K2 toolhead sensor flickers mid-print; a real runout pauses the print, which
    # already sends a high alert with a snapshot.
    "filament sensor": (2, "warning"),
}


def classify(event: str) -> tuple[int, str] | None:
    """ntfy priority and tag for an event line, or None when it isn't worth a notification."""
    if event in ALERTS:
        return ALERTS[event]
    if event.endswith("off target"):
        return 5, "thermometer"
    return None


class Ntfy:
    """Sends notifications in the background so a slow network never delays the watcher."""

    def __init__(self, url: str, token: str = "", snapshot_min: int = 4):
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.snapshot_min = snapshot_min
        self.pending: set[asyncio.Task] = set()

    @classmethod
    def from_env(cls, url: str | None) -> "Ntfy | None":
        url = url or os.environ.get("K2_NTFY", "").strip()
        return cls(url, os.environ.get("K2_NTFY_TOKEN", "").strip()) if url else None

    def event(self, event: str, detail: str) -> None:
        hit = classify(event)
        if hit is None:
            return
        priority, tag = hit
        task = asyncio.get_running_loop().create_task(self._send(event, detail, priority, tag))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def _send(self, event: str, detail: str, priority: int, tag: str) -> None:
        err = await self.send(f"K2: {event}", detail or event, priority, tag, priority >= self.snapshot_min)
        if err:
            # note: stderr, so a failed alert never shows up as a printer event on stdout
            print(f"ntfy: could not send '{event}': {err}", file=sys.stderr, flush=True)

    async def send(self, title: str, message: str, priority: int, tag: str, photo: bool) -> str | None:
        """Publish one notification, with a camera frame when photo is set; the error text or None."""
        params = {"title": title, "message": message, "priority": priority, "tags": tag}
        image = await self._snapshot() if photo else None
        try:
            async with httpx.AsyncClient(timeout=30, headers=self.headers) as c:
                if image:
                    params["filename"] = "k2.jpg"
                    r = await c.put(self.url, params=params, content=image)
                else:
                    r = await c.post(self.url, params=params)
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            # important: httpx's own message holds the URL, and the topic in it is the secret
            return f"HTTP {e.response.status_code} {e.response.reason_phrase}".strip()
        except httpx.HTTPError as e:
            return self.redact(f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)
        return None

    def redact(self, text: str) -> str:
        """Text with the ntfy URL (and so the topic) taken out."""
        topic = self.url.rsplit("/", 1)[-1]
        text = text.replace(self.url, "<ntfy url>")
        return text.replace(topic, "<topic>") if topic else text

    async def _snapshot(self) -> bytes | None:
        """Best-effort camera frame; alerts go out without one if the camera is unavailable."""
        try:
            from k2_mcp import server

            res = await asyncio.wait_for(server.snapshot(max_width=960), 25)
        except Exception:  # noqa: BLE001 - any camera failure just means no picture
            return None
        return None if isinstance(res, str) else res.data

    async def drain(self, timeout: float = 45) -> None:
        if self.pending:
            await asyncio.wait(self.pending, timeout=timeout)
