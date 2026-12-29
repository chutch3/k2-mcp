"""k2-mcp dry: dry a filament spool on the printer's heated bed, holding the chamber at the
filament's drying temperature and pushing problems to your phone (ntfy, see k2-mcp watch).

  k2-mcp dry run --material PETG-CF          # in the foreground until done (Ctrl-C stops it)
  k2-mcp dry run --temp 60 --hours 6
  k2-mcp dry off                             # end a dry started elsewhere

Lay the spool flat on the bed and close the printer first. Nothing may home Z or start a
print while the spool is on the bed: homing brings the bed up to the nozzle.

The bed is the heater and the chamber sensor the thermometer: every few minutes the bed target
moves up or down so the chamber air settles at the drying temperature. The chamber fan, when
there is one, is set to vent just above it, which caps any overshoot. At the end, on `dry off`,
Ctrl-C or a crash the bed goes off and the fan returns to its own target.
"""

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from k2_mcp import config, logs
from k2_mcp.notify import Ntfy

config.load_env()
STATE_DIR = Path(os.environ.get("K2_STATE_DIR", "~/.cache/k2-mcp")).expanduser()
STATE, LOG = STATE_DIR / "dry.json", STATE_DIR / "dry.log"

# note: chamber air °C and hours; common drying guidance, kept below each material's softening point
MATERIALS = {
    "PLA": (45, 6),
    "TPU": (50, 6),
    "PETG": (65, 6),
    "PETG-CF": (65, 8),
    "PET-CF": (65, 8),
    "ABS": (70, 6),
    "ASA": (70, 6),
    "PC": (70, 8),
    "PA": (70, 8),
    "PA-CF": (70, 8),
    "NYLON": (70, 8),
}
MIN_TEMP, MAX_TEMP, MAX_HOURS = 40, 70, 24
BED_MIN, BED_MAX, BED_START_ABOVE, BED_STEP = 50, 100, 25, 5
POLL_S, ADJUST_S, WARMUP_S, LOW_FOR_S, REACH_S = 60, 300, 30 * 60, 5 * 60, 90 * 60
OFFLINE_S, FAN_ABOVE, HOT_ABOVE, BED_LOW_BY, BUSY_POLLS = 5 * 60, 3, 8, 10, 2
ALERT_END = "dry (done|stopped|failed)|ALERT"
STATE_QUERY = ("heater_bed", "print_stats", "idle_timeout", "toolhead", "webhooks")


def plan(
    material: str = "", temp: float | None = None, hours: float | None = None
) -> tuple[float, float] | str:
    """Drying temperature and hours for a material (its family when the exact name isn't known),
    with temp/hours overriding; a refusal string when they can't be worked out or are unsafe."""
    base = None
    # note: try the whole name, then each word, so "Fiberon PETG-rCF08" finds PETG-CF
    for name in [material.strip().upper().replace(" ", "-"), *material.upper().split()]:
        name = name.removesuffix("+")
        family = next((k for k in sorted(MATERIALS, key=len, reverse=True) if name.startswith(k)), None)
        if family and "CF" in name and f"{family.removesuffix('-CF')}-CF" in MATERIALS:
            family = f"{family.removesuffix('-CF')}-CF"  # note: carbon-fibre variants such as PETG-rCF08
        base = MATERIALS.get(name) or (MATERIALS[family] if family else None)
        if base:
            break
    if temp is not None:
        t = float(temp)
    elif base is not None:
        t = float(base[0])
    else:
        known = ", ".join(MATERIALS)
        return f"refused: no drying temperature known for {material!r}; give temp= (°C) or one of {known}"
    h = float(hours if hours is not None else (base[1] if base else 6))
    if not MIN_TEMP <= t <= MAX_TEMP:
        return f"refused: drying temperature must be {MIN_TEMP}–{MAX_TEMP}°C (the bed can't hold more safely)"
    if not 0 < h <= MAX_HOURS:
        return f"refused: hours must be above 0 and at most {MAX_HOURS}"
    return t, h


def bed_start(temp: float) -> float:
    return min(BED_MAX, temp + BED_START_ABOVE)


@dataclass
class Dryer:
    """The decisions of one dry, kept apart from the printer so they can be tested."""

    temp: float
    start: float
    end: float
    bed: float
    homed_z: bool = False
    sensor: bool = True  # note: without a chamber sensor the bed stays where it started
    sent: set[str] = field(default_factory=set)
    low_since: float | None = None
    busy: int = 0
    adjusted: float = 0.0
    flipped: bool = False

    def step(self, s: dict, chamber: float | None, now: float) -> tuple[float | None, list, str | None]:
        """(new bed target or None, alerts as (title, priority, message), why to stop or None).
        A stop reason starting with "handover" means leave the heaters alone (a print took over)."""
        alerts: list[tuple[str, int, str]] = []

        def once(key: str, title: str, prio: int, msg: str) -> None:
            if key not in self.sent:
                self.sent.add(key)
                alerts.append((title, prio, msg))

        wh = s.get("webhooks") or {}
        if wh.get("state") not in (None, "ready"):
            why = logs.klipper_reason(wh.get("state_message", "")) or wh["state"]
            return None, [("Klipper stopped", 5, f"{why}; its heaters are off")], "failed: Klipper stopped"
        ps = (s.get("print_stats") or {}).get("state")
        busy = ps in ("printing", "paused") or (s.get("idle_timeout") or {}).get("state") == "Printing"
        self.busy = self.busy + 1 if busy else 0
        homed = "z" in (s.get("toolhead") or {}).get("homed_axes", "")
        if self.busy >= BUSY_POLLS or (homed and not self.homed_z):
            what = "a print" if ps in ("printing", "paused") else "homing or a screen routine"
            msg = f"{what} started with the spool on the bed; the dry stopped and left the heaters to it"
            return None, [("printer is moving", 5, msg)], "handover: the printer started moving"
        bed = s.get("heater_bed") or {}
        target, now_c = bed.get("target", 0), bed.get("temperature", 0)
        if target == 0 and now < self.end:
            return (
                None,
                [("bed turned off", 3, "the bed was turned off elsewhere, so the dry stopped")],
                ("stopped: the bed was turned off"),
            )
        if abs(target - self.bed) > 0.5:
            msg = f"the bed was set to {target:.0f}°C elsewhere; the dry stopped and left it there"
            return None, [("bed changed", 4, msg)], "handover: the bed target changed"
        if now >= self.end:
            return None, [], "done"
        if chamber is not None and chamber > self.temp + HOT_ABOVE:
            once(
                "hot",
                "chamber too hot",
                5,
                f"{chamber:.0f}°C for a dry at {self.temp:.0f}°C; bed turned down",
            )
            self.bed, self.adjusted = BED_MIN, now
            return self.bed, alerts, None
        if now - self.start > WARMUP_S and now_c < target - BED_LOW_BY:
            self.low_since = self.low_since or now
            if now - self.low_since > LOW_FOR_S:
                once("low", "bed not holding temperature", 4, f"{now_c:.0f}°C for a target of {target:.0f}°C")
        else:
            self.low_since = None
        new = None
        if self.sensor and chamber is not None and now - self.adjusted >= ADJUST_S:
            if chamber < self.temp - 2 and self.bed < BED_MAX:
                new = min(BED_MAX, self.bed + BED_STEP)
            elif chamber > self.temp + 1 and self.bed > BED_MIN:
                new = max(BED_MIN, self.bed - BED_STEP)
            if new is not None:
                self.bed, self.adjusted = new, now
        if (
            chamber is not None
            and now - self.start > REACH_S
            and chamber < self.temp - 5
            and self.bed >= BED_MAX
        ):
            once(
                "reach",
                "chamber not reaching temperature",
                3,
                f"{chamber:.0f}°C with the bed at its {BED_MAX}°C limit; it will dry, only slower",
            )
        if not self.flipped and now >= self.start + (self.end - self.start) / 2:
            self.flipped = True
            alerts.append(("halfway", 3, "flip the spool so the other side is on the bed (and weigh it)"))
        return new, alerts, None


def read_state() -> dict | None:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return None


def write_state(state: dict) -> None:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE)


def running() -> dict | None:
    """The state of a dry whose process is still alive, or None."""
    st = read_state()
    if not st:
        return None
    try:
        os.kill(int(st.get("pid", 0)), 0)
    except (OSError, ValueError):
        return None
    cmdline = Path(f"/proc/{st['pid']}/cmdline")
    # important: PIDs get reused; on Linux make sure it is still a dry before trusting it
    if cmdline.exists() and b"k2_mcp.dry" not in cmdline.read_bytes():
        return None
    return st


def summary(st: dict, now: float | None = None) -> str:
    """One line for status: material, chamber against target, time left."""
    left = max(0, int(st["end"] - (time.time() if now is None else now)))
    chamber = st.get("chamber")
    ch = f"chamber {chamber:.0f}/{st['temp']:.0f}°C, " if chamber is not None else ""
    what = st.get("material") or "filament"
    return f"drying {what}: {ch}bed {st['bed']:.0f}°C, {left // 3600}h{left % 3600 // 60:02d}m left"


def _hhmm(t: float) -> str:
    return time.strftime("%H:%M", time.localtime(t))


async def _sections() -> tuple[str | None, str | None, float | None]:
    """The chamber sensor and chamber fan names and the fan's own target, from the printer's config."""
    from k2_mcp import server

    r = await server._req("GET", "/printer/objects/query", params={"configfile": "settings"}, timeout=30)
    cfg = r.json()["result"]["status"]["configfile"]["settings"]
    sensor = next(
        (n for n in cfg if "chamber" in n and n.startswith(("temperature_sensor", "temperature_fan"))), None
    )
    fan = next((n for n in cfg if n.startswith("temperature_fan ") and "chamber" in n), None)
    original = cfg[fan].get("target_temp") if fan else None
    return sensor, fan, original


async def _fan(fan: str | None, target: float | None) -> None:
    from k2_mcp import server

    if fan and target is not None:
        await server._gcode(
            f"SET_TEMPERATURE_FAN_TARGET TEMPERATURE_FAN={fan.split(' ', 1)[1]} TARGET={target:g}", 15
        )


async def cleanup(st: dict, heaters: bool = True) -> str:
    """Bed off (unless a print took over) and the chamber fan back to its own target."""
    from k2_mcp import server

    notes = []
    try:
        q = await server._query("print_stats")
        printing = q["print_stats"]["state"] in ("printing", "paused")
    except RuntimeError:
        printing = False
    if heaters and not printing:
        try:
            await server._gcode("M140 S0", 15)
            notes.append("bed off")
        except RuntimeError as e:
            notes.append(f"turning the bed off failed ({e}); turn it off at the screen")
    elif printing:
        notes.append("a print is running, so the bed is left to it")
    try:
        await _fan(st.get("fan"), st.get("fan_target"))
        if st.get("fan"):
            notes.append(f"chamber fan back to {st['fan_target']:g}°C")
    except RuntimeError as e:
        notes.append(f"resetting the chamber fan failed ({e}); it goes back at the next restart")
    return "; ".join(notes)


async def run(temp: float, hours: float, material: str = "") -> int:
    """Run one dry until it ends; returns 0 when it finished, 1 when it stopped early."""
    from k2_mcp import server

    ntfy = Ntfy.from_env(None)

    def log(msg: str) -> None:
        print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)

    async def alert(title: str, prio: int, msg: str) -> None:
        log(("ALERT " if prio >= 4 else "") + f"{title}: {msg}")
        if ntfy:
            err = await ntfy.send(
                f"K2 drying: {title}", msg, prio, "warning" if prio >= 4 else "hourglass", prio >= 4
            )
            if err:
                log(f"ntfy: could not send: {err}")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    sensor, fan, fan_target = await _sections()
    q = await server._query(*STATE_QUERY)
    start = time.time()
    d = Dryer(
        temp,
        start,
        start + hours * 3600,
        bed_start(temp),
        homed_z="z" in q["toolhead"].get("homed_axes", ""),
        sensor=sensor is not None,
    )
    st = {
        "pid": os.getpid(),
        "material": material,
        "temp": temp,
        "start": start,
        "end": d.end,
        "bed": d.bed,
        "chamber": None,
        "fan": fan,
        "fan_target": fan_target,
    }
    write_state(st)
    result, heaters = "stopped", True
    try:
        await _fan(fan, temp + FAN_ABOVE)
        await server._gcode(f"M140 S{d.bed:g}", 15)
        what = f"{material or 'filament'} until {_hhmm(d.end)}"
        held = (
            f"chamber held at {temp:g}°C" if sensor else f"no chamber sensor, so the bed stays at {d.bed:g}°C"
        )
        await alert("started", 2, f"{what}, {held}")
        down_since = None
        while not stop.is_set():
            now = time.time()
            try:
                q = await server._query(*STATE_QUERY, *([sensor] if sensor else []))
                down_since = None
            except RuntimeError:
                down_since = down_since or now
                if now - down_since > OFFLINE_S and "offline" not in d.sent:
                    d.sent.add("offline")
                    await alert("printer unreachable", 5, "no answer for 5 min; the bed may still be heating")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), POLL_S)
                continue
            chamber = (q.get(sensor) or {}).get("temperature") if sensor else None
            new, alerts, why = d.step(q, chamber, now)
            log(
                f"bed {q['heater_bed']['temperature']:.0f}/{q['heater_bed']['target']:.0f}"
                + (f" chamber {chamber:.0f}" if chamber is not None else "")
            )
            for a in alerts:
                await alert(*a)
            if new is not None:
                await server._gcode(f"M140 S{new:g}", 15)
                log(f"bed target {new:g}°C")
            st.update(bed=d.bed, chamber=chamber)
            write_state(st)
            if why:
                result, heaters = why, not why.startswith("handover")
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), POLL_S)
        else:
            result = "stopped: dry off"
    finally:
        with contextlib.suppress(Exception):
            # important: never leave the bed heating because the dry failed or was cancelled
            done = await cleanup(st, heaters)
            log(done)
        STATE.unlink(missing_ok=True)
    if result == "done":
        await alert("done", 3, "dry done: bed off; seal the spool with desiccant or load it")
        log("dry done")
    else:
        log(f"dry {result if result.startswith(('stopped', 'failed')) else 'stopped: ' + result}")
    if ntfy:
        await ntfy.drain()
    return 0 if result == "done" else 1


async def off(stale: bool = False) -> str:
    """End a dry: signal its process (which tidies up), or tidy up a dry whose process died.
    stale=True (the backup timer) leaves a running dry alone, e.g. a newer one."""
    st = running()
    if st and stale:
        return "a dry is running; the backup timer leaves it alone"
    if st:
        os.kill(int(st["pid"]), signal.SIGTERM)
        for _ in range(30):
            await asyncio.sleep(1)
            if not STATE.exists():
                return "dry stopped: bed off, chamber fan back to its own target"
        return "dry asked to stop; check the bed is off"
    st = read_state()
    if not st:
        return "no dry running"
    out = await cleanup(st)
    STATE.unlink(missing_ok=True)
    return f"the dry's process had ended; tidied up: {out}"


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="k2-mcp dry", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="dry now, in the foreground")
    r.add_argument(
        "--material", default="", help=f"one of {', '.join(MATERIALS)} (or a variant like PETG-rCF)"
    )
    r.add_argument("--temp", type=float, help="chamber °C, instead of the material's")
    r.add_argument("--hours", type=float, help="instead of the material's")
    o = sub.add_parser("off", help="end a dry")
    o.add_argument(
        "--stale", action="store_true", help="only tidy up a dry whose process died (backup timer)"
    )
    args = p.parse_args(argv)
    if args.cmd == "off":
        print(asyncio.run(off(stale=args.stale)))
        return
    got = plan(args.material, args.temp, args.hours)
    if isinstance(got, str):
        sys.exit(got)
    if running():
        sys.exit("refused: a dry is already running (k2-mcp dry off ends it)")
    try:
        sys.exit(asyncio.run(run(*got, material=args.material)))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
