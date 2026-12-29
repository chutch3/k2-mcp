"""Phone alerts for k2-mcp watch events through ntfy (https://ntfy.sh or a self-hosted server)."""

import asyncio
import json
import os
import sys
import time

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


# note: read-only on purpose: anyone who learns the command topic can publish to it, so no
# command may move, heat or stop the printer
COMMANDS = {"status": "status", "snapshot": "snapshot", "photo": "snapshot", "help": "help"}
HELP = "Send status (progress, temperatures) or snapshot (the same with a camera photo)."
COMMAND_GAP_S = 10  # note: answer at most one command per 10 s, so a burst can't flood the phone
STALE_S = 120  # note: ignore commands older than this, e.g. queued while the watcher was offline
RETRY_S = (5, 15, 30, 60)


def command(text: str) -> str | None:
    """The command a message asks for: its first word, case ignored; "help" when unknown."""
    words = text.strip().lower().split()
    return COMMANDS.get(words[0], "help") if words else None


def classify(event: str) -> tuple[int, str] | None:
    """ntfy priority and tag for an event line, or None when it isn't worth a notification."""
    if event in ALERTS:
        return ALERTS[event]
    if event.endswith("off target"):
        return 5, "thermometer"
    return None


class Ntfy:
    """Sends notifications in the background so a slow network never delays the watcher."""

    def __init__(self, url: str, token: str = "", snapshot_min: int = 4, commands: str = ""):
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.snapshot_min = snapshot_min
        self.pending: set[asyncio.Task] = set()
        self.commands = commands.rstrip("/")
        if self.commands == self.url:
            # important: on one topic the watcher would read its own replies as commands
            print(
                "ntfy: K2_NTFY_COMMANDS must be a different topic from K2_NTFY; commands off", file=sys.stderr
            )
            self.commands = ""
        self.answered = 0.0

    @classmethod
    def from_env(cls, url: str | None) -> "Ntfy | None":
        url = url or os.environ.get("K2_NTFY", "").strip()
        if not url:
            return None
        env = os.environ.get
        return cls(url, env("K2_NTFY_TOKEN", "").strip(), commands=env("K2_NTFY_COMMANDS", "").strip())

    def actions(self) -> str:
        """ntfy action buttons that send status and snapshot to the command topic, or ""."""
        if not self.commands:
            return ""
        return "; ".join(
            f"http, {label}, {self.commands}, body={body}, clear=true"
            for label, body in (("Status", "status"), ("Snapshot", "snapshot"))
        )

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
        image = await self._snapshot() if photo else None
        if photo and not image:
            message += "\n(no photo: the camera didn't answer)"
        params = {"title": title, "message": message, "priority": priority, "tags": tag}
        if self.actions():
            params["actions"] = self.actions()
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
        """Text with the ntfy URLs (and so the topics) taken out."""
        for url in filter(None, (self.url, self.commands)):
            topic = url.rsplit("/", 1)[-1]
            text = text.replace(url, "<ntfy url>")
            text = text.replace(topic, "<topic>") if topic else text
        return text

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

    async def listen(self) -> None:
        """Answer read-only commands sent to the command topic until cancelled."""
        # note: no since means only new messages; ntfy rejects since=now
        since, failures = "", 0
        while True:
            try:
                timeout = httpx.Timeout(15, read=120)  # note: ntfy sends a keepalive every 45 s
                async with (
                    httpx.AsyncClient(timeout=timeout, headers=self.headers) as c,
                    c.stream("GET", f"{self.commands}/json", params={"since": since} if since else {}) as r,
                ):
                    r.raise_for_status()
                    failures = 0
                    async for line in r.aiter_lines():
                        msg = json.loads(line) if line.strip() else {}
                        if msg.get("event") != "message":
                            continue
                        since = msg.get("id") or since
                        await self.answer(msg)
            except httpx.HTTPStatusError as e:
                err = f"HTTP {e.response.status_code} {e.response.reason_phrase}".strip()
                print(f"ntfy: command topic: {err}", file=sys.stderr, flush=True)
            except (httpx.HTTPError, ValueError) as e:
                err = self.redact(f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)
                print(f"ntfy: command topic: {err}", file=sys.stderr, flush=True)
            await asyncio.sleep(RETRY_S[min(failures, len(RETRY_S) - 1)])
            failures += 1

    async def answer(self, msg: dict) -> None:
        """Reply on the alert topic to one command; skips titled, stale and rapid ones."""
        if msg.get("title") or time.time() - msg.get("time", 0) > STALE_S:
            return
        cmd = command(msg.get("message", ""))
        if cmd is None or time.monotonic() - self.answered < COMMAND_GAP_S:
            return
        self.answered = time.monotonic()
        print(f"ntfy: command {cmd}", file=sys.stderr, flush=True)
        if cmd == "help":
            err = await self.send("K2: commands", HELP, 3, "question", photo=False)
        else:
            err = await self.send(f"K2: {cmd}", await self._status(), 3, "memo", photo=cmd == "snapshot")
        if err:
            print(f"ntfy: could not answer '{cmd}': {err}", file=sys.stderr, flush=True)

    async def _status(self) -> str:
        """The printer's status text, or why it isn't available."""
        try:
            from k2_mcp import server

            return await asyncio.wait_for(server.status(), 20)
        except Exception as e:  # noqa: BLE001 - the reply says what went wrong instead
            return f"status unavailable: {type(e).__name__}"
