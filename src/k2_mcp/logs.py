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
# note: logged at INFO, but they are what actually stopped the boards
BOARD = re.compile(
    r"MCU '[^']+' shutdown|Timer too close|Stepper too far in past|Lost communication|Rescheduled timer"
)
TEMP = re.compile(r"extruder: target=([\d.]+) temp=([\d.]+)")
FROZEN = re.compile(r"EVENT LOOP BLOCKED: ([\d.]+) seconds")
GAP_S = 5  # note: klippy.log writes stats every few seconds; a longer silence is a stall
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


def _stamp(line: str) -> float | None:
    """Seconds (with milliseconds) of a log line's timestamp, for finding gaps."""
    m = re.search(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:[,.](\d{3}))?", line[:40])
    if not m:
        return None
    t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
    return t + (int(m.group(2)) / 1000 if m.group(2) else 0)


def _before(lines: list[str], start: datetime, when: datetime) -> list[str]:
    return [line for line in lines if (t := _when(line)) is not None and start <= t <= when]


def _collapse(lines: list[str]) -> list[str]:
    """'HH:MM:SS message' per distinct message, with how often it repeated."""
    seen: dict[str, list] = {}
    for line in lines:
        text = re.sub(r"^.*?\] \[[^\]]*\] ", "", line).strip()[:160]
        t = _when(line)
        seen.setdefault(text, [t, 0])[1] += 1
    return [
        f"{t:%H:%M:%S} {text}" + (f" (×{n})" if n > 1 else "")
        for text, (t, n) in seen.items()
        if t is not None
    ]


def _story(window: list[str], moonraker: str, start: datetime, when: datetime) -> list[str]:
    """Board shutdowns, the last nozzle reading, freezes, and what they point to."""
    out = []
    boards = [line for line in window if BOARD.search(line)]
    if boards:
        out.append("  board messages before it:\n    " + "\n    ".join(_collapse(boards)[-MAX_ERRORS:]))
    temps = [(line, m) for line in window if (m := TEMP.search(line))]
    if temps:
        line, m = temps[-1]
        t = _when(line)
        out.append(
            f"  last nozzle reading: {float(m.group(2)):.1f}/{float(m.group(1)):.0f}°C at {t:%H:%M:%S}"
        )
    gaps, prev = [], None
    for line in window:
        t = _stamp(line)
        if t is None:
            continue
        if prev is not None and t - prev >= GAP_S:
            gaps.append((prev, t))
        prev = t
    blocked = [
        float(m.group(1))
        for line in moonraker.splitlines()
        if (m := FROZEN.search(line))
        and (t := _when(line))
        and start <= t <= when + timedelta(seconds=CLIENTS_S)
    ]
    froze = bool(gaps or blocked)
    if gaps:
        a, b = max(gaps, key=lambda g: g[1] - g[0])
        out.append(
            f"  klippy.log went silent for {b - a:.0f} s "
            f"({datetime.fromtimestamp(a):%H:%M:%S}–{datetime.fromtimestamp(b):%H:%M:%S})"
        )
    if blocked:
        out.append(f"  moonraker.log: its event loop was blocked for {max(blocked):.0f} s")
    stalled = any("too far in past" in b or "Timer too close" in b for b in boards)
    if froze and stalled:
        out.append(
            "  cause: the printer's own computer stalled, so moves reached the boards too late and they "
            "shut down; a heater error at the same time is a side effect (no readings from a stopped "
            "board). Low memory is the usual reason: check the printer computer's free memory below, "
            "and turn the printer off and on to free it"
        )
    return out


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
        window = _before(lines[:at], start, when)
        out.extend(_story(window, moonraker, start, when))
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
