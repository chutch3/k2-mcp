"""Reading Klipper's state and logs: why it shut down, and who was connected when it did."""

import re
from datetime import datetime, timedelta

STAMP = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
SHUTDOWN = "Transition to shutdown state:"
# note: routine CFS RS-485 polling chatter in klippy.log, not real problems
NOISE = (
    "get response or timeout",
    "buf_len = 0x0",
    "cmd_485_send_data_with_response timeout",
    "Serial_485: got",
)
BEFORE_S, CLIENTS_S, MAX_ERRORS = 30, 60, 8
DEVICES = (
    ("Android", "Android"),
    ("iPhone", "iPhone"),
    ("iPad", "iPad"),
    ("Windows", "Windows"),
    ("Macintosh", "Mac"),
    ("Linux", "Linux"),
)


def klipper_reason(message: str) -> str:
    """The readable part of Klipper's state message; the K2 wraps it as {"code":"key1", "msg":"..."}."""
    m = re.search(r'"msg":\s*"([^"\n]*)', message or "")
    text = m.group(1) if m else (message or "").strip().splitlines()[0] if (message or "").strip() else ""
    return text.strip().rstrip("\\").strip()


def _when(line: str) -> datetime | None:
    m = STAMP.search(line[:40])
    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S") if m else None


def _device(agent: str) -> str:
    return next((name for key, name in DEVICES if key in agent), "")


def clients(moonraker: str, before: datetime) -> list[str]:
    """Moonraker clients that connected in the CLIENTS_S seconds before `before`: name, type,
    address and device. Never the request lines themselves, which carry access tokens."""
    start = before - timedelta(seconds=CLIENTS_S)
    out: list[tuple[datetime, str]] = []
    apps: dict[str, list] = {}  # note: who -> [first, last, count]; web pages reconnect often
    ip = agent = ""
    for line in moonraker.splitlines():
        t = _when(line)
        if t is None or not start <= t <= before:
            continue
        if "log_request()" in line and "POST /printer/emergency_stop" in line:
            m = re.search(r"\((\d+\.\d+\.\d+\.\d+|[0-9a-f:]+)\)", line)
            out.append(
                (t, f"{t:%H:%M:%S} an HTTP emergency stop from {m.group(1) if m else 'an unknown address'}")
            )
        elif "log_request()" in line and "/websocket" in line:
            m = re.search(r"\((\d+\.\d+\.\d+\.\d+|[0-9a-f:]+)\)", line)
            ip = m.group(1) if m else ""
        elif "Websocket Opened" in line:
            m = re.search(r"User Agent: (.*?), Host Name:", line)
            agent = _device(m.group(1)) if m else ""
        elif "Client Identified" in line:
            m = re.search(r"Name: ([^,]+), Version: [^,]*, Type: (\w+)", line)
            if m:
                who = (
                    f"{m.group(1)} ({m.group(2)})"
                    + (f" from {ip}" if ip else "")
                    + (f" on {agent}" if agent else "")
                )
                seen = apps.setdefault(who, [t, t, 0])
                seen[1], seen[2] = t, seen[2] + 1
            ip = agent = ""
    for who, (first, last, n) in apps.items():
        more = f" ({n} times since {first:%H:%M:%S})" if n > 1 else ""
        out.append((last, f"{last:%H:%M:%S} {who} connected{more}"))
    return [text for _, text in sorted(out)]


def last_shutdown(klippy: str, moonraker: str = "") -> str | None:
    """What klippy.log (and moonraker.log) say about the latest shutdown, or None if there is none."""
    lines = klippy.splitlines()
    at = next((i for i in range(len(lines) - 1, -1, -1) if SHUTDOWN in lines[i]), None)
    if at is None:
        return None
    when = _when(lines[at])
    reason = lines[at].split(SHUTDOWN, 1)[1].strip()
    out = [f"last shutdown: {when or '?'} — {reason}"]
    after = "\n".join(lines[at : at + 600])
    if '"method": "emergency_stop"' in after or "webhooks request" in reason:
        out.append(
            "  cause: a client asked for an emergency stop: the stop button of a web page or app "
            "(Fluidd, Mainsail, the Creality app) or an API call; Klipper itself was fine"
        )
    if when is not None:
        start = when - timedelta(seconds=BEFORE_S)
        errors = []
        for line in lines[:at]:
            t = _when(line)
            if t is None or t < start or not re.search(r"\[(ERROR|WARNING)\]|!!", line):
                continue
            if not any(n in line for n in NOISE):
                errors.append(line[:200])
        out.append(
            f"  errors in the {BEFORE_S} s before:"
            + (
                "\n    " + "\n    ".join(errors[-MAX_ERRORS:])
                if errors
                else " none (routine CFS chatter left out)"
            )
        )
        if moonraker:
            who = clients(moonraker, when)
            out.append(
                f"  connected to Moonraker in the {CLIENTS_S} s before:"
                + ("\n    " + "\n    ".join(who) if who else " nobody new")
            )
    return "\n".join(out)
