"""k2-mcp watch: stream K2 printer events (one line each) from Moonraker's websocket.

Meant to run as a background task: every line is an event worth reacting to, and it
exits when the --until event happens or the print ends/fails.

  k2-mcp watch --until done           # default: until the print finishes, fails or is cancelled
  k2-mcp watch --until first_layer
  k2-mcp watch --until bed_soaked --soak 15
  k2-mcp watch --until any            # exit on the first event
  k2-mcp watch --progress 25          # also report every 25 %
  k2-mcp watch --ntfy https://ntfy.sh/your-topic   # also push alerts to your phone (or set K2_NTFY)

With K2_NTFY_COMMANDS set to a second topic, it also answers status and snapshot sent there.
"""

import argparse
import asyncio
import contextlib
import json
import os
import re
import sys
import time

import httpx
import websockets

from k2_mcp import config, logs
from k2_mcp.gcodefile import layer_offset
from k2_mcp.notify import Ntfy

config.load_env()
HOST = os.environ.get("K2_HOST", "").strip()
WS = f"ws://{HOST}:7125/websocket"
HTTP = f"http://{HOST}:7125"

SUBSCRIBE = {
    "print_stats": ["state", "filename", "message", "print_duration"],
    "virtual_sdcard": ["progress", "file_position"],
    "heater_bed": ["temperature", "target"],
    "extruder": ["temperature", "target"],
    "toolhead": ["position"],
    "pause_resume": ["is_paused"],
    "filament_switch_sensor filament_sensor": ["filament_detected"],
}
TERMINAL = {"complete", "error", "cancelled"}
# important: the end G-code (unload, park) sits in the last few hundred bytes before Moonraker's
# gcode_end_byte; Klipper also reads a little ahead of the move it runs, so allow some slack.
END_SLACK_BYTES, END_PROGRESS = 1024, 0.995
DRIFT_C, DRIFT_S = 10, 45  # note: heater off target by >10 °C for >45 s while printing = problem


NOTIFY: Ntfy | None = None


def emit(event: str, detail: str = "") -> None:
    print(f"{time.strftime('%H:%M:%S')} {event}" + (f" — {detail}" if detail else ""), flush=True)
    if NOTIFY:
        NOTIFY.event(event, detail)


def merge(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict):
            dst.setdefault(k, {}).update(v)
        else:
            dst[k] = v


async def klipper_why(fallback: str) -> str:
    """Klipper's reason for stopping (e.g. an emergency stop from a web page), or `fallback`."""
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{HTTP}/printer/info")
        reason = logs.klipper_reason(r.json()["result"].get("state_message", ""))
    except (httpx.HTTPError, ValueError, KeyError):
        return fallback
    return f"{fallback}: {reason} (diagnose says more)" if reason else fallback


async def metadata(filename: str) -> dict:
    if not filename:
        return {}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{HTTP}/server/files/metadata", params={"filename": filename})
            return r.json().get("result", {})
    except (httpx.HTTPError, ValueError):
        return {}


class Watcher:
    def __init__(self, args):
        self.a = args
        self.s: dict = {}
        self.meta: dict = {}
        self.file = None
        self.state = None
        self.first_layer_done = False
        self.reached = {"heater_bed": None, "extruder": None}
        self.bed_reached_at = None
        self.soak_reported = False
        self.drift_since = {"heater_bed": None, "extruder": None}
        self.drift_reported = {"heater_bed": False, "extruder": False}
        self.next_pct = args.progress or None
        self.done = False
        self.filament = None
        self.layer2 = None

    def finish(self, event: str, detail: str = "") -> None:
        emit(event, detail)
        self.done = True

    def hit(self, name: str, event: str, detail: str = "") -> None:
        """Report an event; stop if it's the one we're waiting for."""
        if self.a.until in (name, "any"):
            self.finish(event, detail)
        else:
            emit(event, detail)

    async def update(self, diff: dict, initial: bool = False) -> None:
        merge(self.s, diff)
        ps = self.s.get("print_stats", {})

        if ps.get("filename") != self.file:
            self.file = ps.get("filename")
            self.meta = await metadata(self.file)
            self.layer2 = await layer_offset(HTTP, self.file) if self.file else None
            self.first_layer_done = False
            self.next_pct = self.a.progress or None

        st = ps.get("state")
        if st != self.state:
            prev, self.state = self.state, st
            if prev is not None:
                if st in TERMINAL:
                    dur = int(ps.get("print_duration", 0))
                    self.finish(
                        f"print {st}",
                        f"{self.file} after {dur // 3600}h{dur % 3600 // 60:02d}m"
                        + (f"; {ps['message']}" if ps.get("message") else ""),
                    )
                    return
                if st == "paused":
                    self.hit(
                        "paused", "print paused", ps.get("message") or "check the printer / planned pause?"
                    )
                elif st == "printing" and prev == "paused":
                    emit("print resumed")
                elif st == "printing":
                    self.hit("started", "print started", self.file or "")
                else:
                    self.hit("change", f"state {prev} → {st}")
        if "message" in diff.get("print_stats", {}) and ps.get("message") and st not in TERMINAL:
            emit("printer message", ps["message"])

        printing = st == "printing"

        # note: when the watcher starts mid-print, past milestones are skipped silently
        file_pos = self.s.get("virtual_sdcard", {}).get("file_position") or 0
        if printing and not self.first_layer_done and self.layer2 and file_pos >= self.layer2:
            self.first_layer_done = True
            if not initial:
                z = (self.s.get("toolhead", {}).get("position") or [0, 0, 0])[2]
                self.hit("first_layer", "first layer done", f"layer 2 started, z {z:.2f}")

        if printing and self.next_pct:
            pct = (self.s.get("virtual_sdcard", {}).get("progress") or 0) * 100
            if initial:
                while self.next_pct <= pct:
                    self.next_pct += self.a.progress
            elif pct >= self.next_pct:
                emit("progress", f"{pct:.0f}%")
                while self.next_pct <= pct:
                    self.next_pct += self.a.progress

        now = time.monotonic()
        for h, label in (("heater_bed", "bed"), ("extruder", "nozzle")):
            hs = self.s.get(h, {})
            temp, tgt = hs.get("temperature", 0), hs.get("target", 0)
            if tgt <= 0:
                self.reached[h] = None
                if h == "heater_bed":
                    self.bed_reached_at, self.soak_reported = None, False
                continue
            # important: within 2 °C either way; cooling towards a lower target (the K2 drops
            # the nozzle to 140 °C to probe) must not count as reached, or it reads as drift.
            if self.reached[h] != tgt and abs(temp - tgt) <= 2:
                self.reached[h] = tgt
                if h == "heater_bed":
                    self.bed_reached_at, self.soak_reported = now, False
                if not printing:
                    self.hit(f"{label}_ready", f"{label} reached {tgt:.0f}°C")
            if (
                h == "heater_bed"
                and self.bed_reached_at
                and not self.soak_reported
                and now - self.bed_reached_at >= self.a.soak * 60
            ):
                self.soak_reported = True
                if not printing:
                    self.hit("bed_soaked", f"bed held {tgt:.0f}°C for {self.a.soak:g} min")
            # note: drift only counts once printing and the heater had reached its target
            if printing and self.reached[h] == tgt and abs(temp - tgt) > DRIFT_C:
                since = self.drift_since[h] = self.drift_since[h] or now
                if now - since > DRIFT_S and not self.drift_reported[h]:
                    self.drift_reported[h] = True
                    self.hit("drift", f"{label} off target: {temp:.0f}°C vs {tgt:.0f}°C for {DRIFT_S}s+")
            else:
                self.drift_since[h] = None
                self.drift_reported[h] = False

        # important: runout is transition-only; the K2 can report filament_detected=False
        # mid-print while the CFS is feeding fine.
        fs = diff.get("filament_switch_sensor filament_sensor", {})
        if "filament_detected" in fs:
            was, self.filament = self.filament, fs["filament_detected"]
            if printing and was is True and not self.filament:
                if self.in_end_routine():
                    # note: logged without a phone alert: the K2 pulls filament back to the CFS here
                    emit("filament unloaded", "toolhead sensor went to none in the end-of-print routine")
                else:
                    self.hit("runout", "filament sensor", "toolhead sensor went from filament to none")

    def in_end_routine(self) -> bool:
        """True once the printer has read past the last printed move, into the end G-code."""
        vs = self.s.get("virtual_sdcard", {})
        end = self.meta.get("gcode_end_byte")
        if end:
            return (vs.get("file_position") or 0) >= end - END_SLACK_BYTES
        return (vs.get("progress") or 0) >= END_PROGRESS

    def console(self, msg: str) -> None:
        if msg.startswith("!!") or re.search(r"key\d{3}", msg):
            self.hit("error", "printer error", msg.strip()[:200])


async def run(args) -> int:
    listener = asyncio.create_task(NOTIFY.listen()) if NOTIFY and NOTIFY.commands else None
    try:
        return await watch(args)
    finally:
        if listener:
            listener.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await listener
        if NOTIFY:
            await NOTIFY.drain()


async def watch(args) -> int:
    w = Watcher(args)
    down_since = None
    while not w.done:
        try:
            async with websockets.connect(
                WS, open_timeout=15, ping_interval=20, ping_timeout=20, max_size=None
            ) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "printer.objects.subscribe",
                            "params": {"objects": SUBSCRIBE},
                        }
                    )
                )
                if down_since and time.monotonic() - down_since > 60:
                    emit("reconnected", f"after {int(time.monotonic() - down_since)}s offline")
                down_since = None
                first = w.state is None
                async for raw in ws:
                    m = json.loads(raw)
                    if m.get("id") == 1:
                        await w.update(m["result"]["status"], initial=first)
                        if first:
                            ps = w.s.get("print_stats", {})
                            pct = (w.s.get("virtual_sdcard", {}).get("progress") or 0) * 100
                            emit(
                                "watching",
                                f"state {ps.get('state')}, {ps.get('filename') or 'no file'}, "
                                f"{pct:.0f}%, until={args.until}",
                            )
                            first = False
                            if (
                                args.until == "done"
                                and w.state in TERMINAL | {"standby"}
                                and not args.wait_start
                            ):
                                w.finish("nothing to watch", f"printer is {w.state}")
                    elif m.get("method") == "notify_status_update":
                        await w.update(m["params"][0])
                    elif m.get("method") == "notify_gcode_response":
                        w.console(m["params"][0])
                    elif m.get("method") in ("notify_klippy_shutdown", "notify_klippy_disconnected"):
                        w.finish("klipper down", await klipper_why(m["method"].split("_", 2)[-1]))
                    if w.done:
                        break
        except (TimeoutError, OSError, websockets.WebSocketException) as e:
            down_since = down_since or time.monotonic()
            if time.monotonic() - down_since > args.offline_min * 60:
                emit("lost contact", f"printer unreachable for {args.offline_min:g} min ({type(e).__name__})")
                return 2
            await asyncio.sleep(5)
    return 0


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="k2-mcp watch", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--until",
        default="done",
        choices=[
            "done",
            "first_layer",
            "paused",
            "started",
            "bed_ready",
            "nozzle_ready",
            "bed_soaked",
            "error",
            "drift",
            "runout",
            "change",
            "any",
        ],
    )
    p.add_argument("--soak", type=float, default=15, help="minutes at temp for bed_soaked (default 15)")
    p.add_argument("--progress", type=float, default=0, help="also report every N %% (0 = off)")
    p.add_argument(
        "--wait-start", action="store_true", help="with --until done: keep waiting if no print is running yet"
    )
    p.add_argument("--offline-min", type=float, default=10, help="give up after N min unreachable")
    p.add_argument(
        "--ntfy",
        metavar="URL",
        help="push alerts to this ntfy topic URL (default: $K2_NTFY; $K2_NTFY_TOKEN for a private server)",
    )
    args = p.parse_args(argv)
    global NOTIFY
    NOTIFY = Ntfy.from_env(args.ntfy)
    if not HOST:
        sys.exit("set K2_HOST to the printer's IP or hostname")
    try:
        sys.exit(asyncio.run(run(args)))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
