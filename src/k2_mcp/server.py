"""K2 MCP: compact, retry-tolerant tools for a Creality K2 (+CFS) via Moonraker."""

import asyncio
import contextlib
import functools
import io
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import anyio
import httpx
from mcp.server.mcpserver import Image, MCPServer

from k2_mcp import calibration as calib
from k2_mcp import calmath, cfs, config, health, logs, printerconfig, projectfile
from k2_mcp import dry as drying
from k2_mcp.creality import CREALITY_ERRORS, creality, creality_set
from k2_mcp.gcodecheck import check, parents, presets, settings, used_slots
from k2_mcp.gcodefeatures import features
from k2_mcp.gcodefile import layer_offset
from k2_mcp.notify import Ntfy

config.load_env()
HOST = os.environ.get("K2_HOST", "").strip()
BASE = f"http://{HOST}:7125"
NO_HOST = "K2_HOST is not set: give the printer's IP or hostname in the K2_HOST environment variable" + (
    f" or in {config.ENV_FILE} ({config.problem})" if config.problem else ""
)
MAX_BED, MAX_NOZZLE = 110, 300
BLOCKED_GCODE = ("SAVE_CONFIG", "FIRMWARE_RESTART", "RESTART", "M112")
# important: these make Klipper believe a position it hasn't measured (or move without one); the
# printer's own routines then trust it, and on a K2 that slammed the head into the frame
POSITION_GCODE = ("SET_KINEMATIC_POSITION", "FORCE_MOVE", "SET_STEPPER_ENABLE")

KNOWN_CODES = {
    "key768": "G28 Z detection timeout: the bed-height probe failed during homing. "
    "Usually a cold bed drifting while it heats, or a blob on the nozzle. "
    "Fix: preheat the bed ~15 min (heat bed=60 + wait until=bed_soaked), "
    "clean the nozzle tip and the bed centre.",
    "key528": "Printing without extruding: the extruder is turning but filament isn't moving. "
    "Usually spool drag or a tangle (pull some slack), wet or brittle filament, or a partial clog. "
    "The print pauses; resume once filament feeds freely.",
    "key784": "Extruder motor overcurrent: the extruder gears are stalled, almost always a jam "
    "(filament wrapped round the gears, common with TPU). Clear the extruder, then power-cycle "
    "to clear the latched error.",
    "key845": "Nozzle blocked: filament can't get through the nozzle. Heat it (PLA 240-260 °C) and "
    "push filament through by hand; stop if it clicks. A cold pull clears stubborn clogs.",
    "key846": "The CFS is feeding slower than the extruder pulls (empty printing): a tangled or "
    "stuck spool, a kinked tube, or the CFS feeder slipping. Check the spool turns freely.",
}

logging.getLogger("httpx").setLevel(logging.WARNING)
mcp = MCPServer("k2")

# note: routine CFS RS-485 polling chatter in klippy.log, not real problems.
LOG_NOISE = ("get response or timeout", "buf_len = 0x0", "cmd_485_send_data_with_response timeout")


async def _req(method: str, path: str, tries: int = 4, timeout: float = 15, **kw):
    """Moonraker HTTP call with retries: printers often sit on flaky Wi-Fi."""
    if not HOST:
        raise RuntimeError(NO_HOST)
    last = None
    for i in range(tries):
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.request(method, BASE + path, **kw)
            r.raise_for_status()
            return r
        except (httpx.HTTPError, ValueError) as e:
            last = e
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500:
                break
            await asyncio.sleep(1.5 * (i + 1))
    raise RuntimeError(f"printer unreachable or refused ({method} {path}): {last}")


async def _query(*objs: str) -> dict:
    q = "&".join(o.replace(" ", "%20") for o in objs)
    r = await _req("GET", f"/printer/objects/query?{q}")
    return r.json()["result"]["status"]


STILL_RUNNING = "sent; the printer is still running it (check status or wait before sending it again)"


def _error_text(r: httpx.Response) -> str:
    """Dig the readable message out of Moonraker's error; the K2 nests Klipper's as text."""
    try:
        msg = r.json()["error"]
        msg = str(msg.get("message", msg) if isinstance(msg, dict) else msg)
    except (ValueError, KeyError):
        msg = r.text
    # note: the K2's message is a repr like {'error': ..., 'message': '{"code":"key69", "msg": "..."}'}
    inner = re.search(r'"msg":\s*"((?:[^"\\]|\\.)*)"', msg)
    code = re.search(r'"code":\s*"(key\d+)"', msg)
    if inner:
        text = inner.group(1).replace("\\'", "'").replace('\\"', '"')
        return text + (f" ({code.group(1)})" if code else "")
    return msg[:200]


async def _gcode(script: str, wait: float = 120) -> str | None:
    """Send G-code once; None if it was sent but hadn't finished within `wait` seconds."""
    if not HOST:
        raise RuntimeError(NO_HOST)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15, read=wait)) as c:
            r = await c.post(BASE + "/printer/gcode/script", params={"script": script})
    except httpx.ReadTimeout:
        # important: Moonraker answers only when Klipper finishes the script; a read timeout
        # means it was delivered and is still running (RESUME reheats and purges for minutes).
        global _running
        _running = script.splitlines()[0]
        return None
    except httpx.HTTPError as e:
        raise RuntimeError(f"printer unreachable ({type(e).__name__}): {e}") from e
    if r.is_error:
        raise RuntimeError(f"printer refused: {_error_text(r)}")
    return r.json().get("result", "ok")


async def _send(script: str, wait: float) -> str:
    """Send a control command and report the printer's state, noting when it is still running."""
    done = await _gcode(script, wait)
    return ("" if done is not None else f"{script}: {STILL_RUNNING}\n") + _format(await _state())


BUSY = (
    "refused: the printer is busy with commands from the touchscreen or another app (a Load, Unload "
    "or Flush looks like this). Wait for it to finish, then try again."
)
BUSY_OURS = "refused: the printer is still running an earlier command from here ({}). Wait for it to finish."
SETTLE_S, SETTLE_STEP_S = 2.0, 0.5

# note: one printer command from this server at a time; calls made together queue in order.
_lock = asyncio.Lock()
# note: first line of our last command that was still running when we stopped waiting for it.
_running: str | None = None


def _serial(fn):
    """Run a printer-changing tool only after this server's earlier ones have finished."""

    @functools.wraps(fn)
    async def run(*args, **kwargs):
        async with _lock:
            return await fn(*args, **kwargs)

    return run


def _busy(st: dict) -> bool:
    """True while Klipper runs commands outside a print, e.g. a touchscreen Load or Flush."""
    # important: a screen Load/Flush shows up only as idle_timeout 'Printing' with print_stats
    # idle; commands sent then fight the routine (heating, extruding into its purge).
    return st["ps"]["state"] not in ("printing", "paused") and (
        st["s"].get("idle_timeout", {}).get("state") == "Printing"
    )


async def _idle_state() -> tuple[dict, str | None]:
    """Print, toolhead and extruder state plus a refusal if the printer stays busy with commands
    that aren't ours. Call with _lock held, so our own commands have already returned."""
    global _running
    # important: the busy flag lingers a moment after a command returns; recheck briefly so a call
    # sent straight after another isn't refused, while a real screen routine (much longer) still is.
    # One small query per check: a full _state() can listen to the Creality socket for 2 s.
    end = time.monotonic() + SETTLE_S
    while True:
        q = await _query("print_stats", "idle_timeout", "toolhead", "extruder")
        st = {"ps": q["print_stats"], "s": q}
        if not _busy(st) or time.monotonic() >= end:
            break
        await asyncio.sleep(SETTLE_STEP_S)
    if not _busy(st):
        _running = None
        return st, None
    return st, BUSY_OURS.format(_running) if _running else BUSY


async def _metadata(filename: str) -> dict:
    if not filename:
        return {}
    try:
        r = await _req("GET", "/server/files/metadata", params={"filename": filename}, tries=2)
        return r.json()["result"]
    except RuntimeError:
        return {}


def _hms(sec) -> str:
    sec = int(sec or 0)
    return f"{sec // 3600}h{sec % 3600 // 60:02d}m"


CR_MAX_AGE_S = 10.0
# note: (when it was read, the Creality websocket's pushed status); reading it takes ~2 s
_cr_cache: tuple[float, dict] | None = None


def _cr_store(cr: dict) -> dict:
    global _cr_cache
    if cr:
        _cr_cache = (time.monotonic(), cr)
    return cr


async def _cr(max_age: float = CR_MAX_AGE_S) -> dict:
    """Creality's status (layer numbers, time left, error flags, light), reused for max_age seconds."""
    if _cr_cache and time.monotonic() - _cr_cache[0] < max_age:
        return _cr_cache[1]
    try:
        return _cr_store(await creality(HOST, listen=2))
    except CREALITY_ERRORS:  # note: optional extra; never fail status on it
        return {}


async def _state(cr_age: float | None = CR_MAX_AGE_S) -> dict:
    """Printer state; cr_age None skips Creality's status (layer, error flags) for a fast read."""
    s = await _query(
        "print_stats",
        "virtual_sdcard",
        "extruder",
        "heater_bed",
        "toolhead",
        "box",
        "filament_rack",
        "pause_resume",
        "idle_timeout",
        "temperature_sensor chamber_temp",
        "webhooks",
        "filament_switch_sensor filament_sensor",
    )
    ps = s["print_stats"]
    meta = await _metadata(ps.get("filename", ""))
    cr = {} if cr_age is None else await _cr(cr_age)
    return {"s": s, "ps": ps, "meta": meta, "cr": cr}


def _cfs_lines(box: dict, rack: dict | None = None) -> list[str]:
    out = []
    found = cfs.slots(box, rack)
    for n, unit in enumerate(cfs.UNITS, 1):
        mine = [x for x in found if x["unit"] == n]
        if not mine:
            continue
        slots = " ".join(
            f"{x['slot'][2]}={x['colour'] or '-'}" + (f" {x['material']}" if x["material"] else "")
            for x in mine
        )
        u = box.get(unit) or {}
        extra = []
        if u.get("temperature") not in (None, "-1"):
            extra.append(f"{u['temperature']}°C")
        if u.get("dry_and_humidity") not in (None, "-1"):
            extra.append(f"RH {u['dry_and_humidity']}%")
        out.append(f"CFS {unit}: {slots}" + (f" ({', '.join(extra)})" if extra else ""))
    spool = [x for x in found if x["slot"] == cfs.SPOOL]
    if spool:
        out.append(f"spool holder: {spool[0]['colour'] or 'colour not set'}")
    elif not out:
        out.append("CFS: none connected")
    return out


def _sensor_text(sensor: dict | None) -> str:
    if not sensor or sensor.get("filament_detected") is None:
        return ""
    return " | filament at toolhead" if sensor["filament_detected"] else " | no filament at toolhead"


async def _host() -> str | None:
    """The printer computer's memory and uptime line, None when Moonraker doesn't say."""
    try:
        r = await _req("GET", "/machine/proc_stats", tries=1, timeout=5)
        return health.host_line(r.json()["result"])
    except (RuntimeError, KeyError, ValueError):
        return None


def _format(st: dict) -> str:
    s, ps, meta = st["s"], st["ps"], st["meta"]
    ex, bed, th = s["extruder"], s["heater_bed"], s["toolhead"]
    ch = s.get("temperature_sensor chamber_temp", {})
    lines = [f"state: {ps['state']}" + (f" — {ps['message']}" if ps.get("message") else "")]
    wh = s.get("webhooks") or {}
    if wh.get("state") not in (None, "ready"):
        # important: after a shutdown print_stats keeps its last state, so a dead printer reads "paused"
        reason = logs.klipper_reason(wh.get("state_message", ""))
        lines.insert(
            0,
            f"klipper: {wh['state']}"
            + (f" — {reason}" if reason else "")
            + "; the state below is from before it (diagnose says why; restart_firmware clears it)",
        )
    elif "idle_timeout" in s and _busy({"ps": ps, "s": s}):
        lines.append(
            "busy: commands are running outside a print (a touchscreen Load, Unload or Flush, or another app)"
        )
    if ps.get("filename"):
        prog = s["virtual_sdcard"].get("progress", 0) or 0
        line = (
            f"file: {ps['filename']} | {prog * 100:.1f}% | printing {_hms(ps['print_duration'])}"
            f" (total {_hms(ps['total_duration'])})"
        )
        est = meta.get("estimated_time")
        if est and ps["state"] == "printing" and prog > 0.01:
            line += f" | ~{_hms(max(est * (1 - prog), 0))} left (slicer est {_hms(est)})"
        lines.append(line)
        z = th["position"][2]
        lh, flh = meta.get("layer_height"), meta.get("first_layer_height")
        cr = st.get("cr") or {}
        if ps["state"] in ("printing", "paused") and cr.get("TotalLayer"):
            left = cr.get("printLeftTime")
            lines.append(
                f"layer {cr.get('layer')}/{cr['TotalLayer']} | z {z:.2f} mm"
                + (f" | printer says {_hms(left)} left" if left else "")
            )
        elif ps["state"] in ("printing", "paused") and lh and flh and z >= flh:
            layer = round((z - flh) / lh) + 1
            total = meta.get("object_height") and round((meta["object_height"] - flh) / lh) + 1
            lines.append(f"z {z:.2f} mm ≈ layer {layer}" + (f"/{total}" if total else ""))
    lines.append(
        f"nozzle {ex['temperature']:.0f}/{ex['target']:.0f}°C | bed {bed['temperature']:.0f}/"
        f"{bed['target']:.0f}°C | chamber {ch.get('temperature', 0):.0f}°C"
        f" | homed '{th.get('homed_axes', '')}'"
        + (f" | PA {ex['pressure_advance']:g}" if ex.get("pressure_advance") is not None else "")
        + _sensor_text(s.get("filament_switch_sensor filament_sensor"))
    )
    if dried := drying.running():
        lines.append(
            drying.summary(dried) + " (nothing may home Z or start a print until the spool is off the bed)"
        )
    lines += _cfs_lines(s.get("box", {}), s.get("filament_rack"))
    err = (st.get("cr") or {}).get("err") or {}
    if err.get("errcode") or err.get("key"):
        lines.append(
            f"printer error flag: code {err.get('errcode')} key {err.get('key')} {err.get('value', '')}"
        )
    return "\n".join(lines)


@mcp.tool()
async def status() -> str:
    """One compact snapshot: Klipper's state when it isn't ready, print state/file/progress/ETA/layer,
    temps, live pressure advance, the toolhead filament sensor, CFS slot colours, whether a screen
    routine is running, and the printer computer's free memory (with a warning when it's low)."""
    host = await _host()
    return _format(await _state()) + (f"\n{host}" if host else "")


@mcp.tool()
async def printer_config(section: str = "", key: str = "", full: bool = False) -> str:
    """Read the printer's loaded Klipper configuration, read-only (it never changes printer.cfg):
    limits, sensors, macros, the pressure advance it starts with, the idle timeout, and so on.
    Without section: every section name, grouped by kind (gcode_macro, temperature_sensor, ...).
    section: an exact name or part of one ("chamber" finds temperature_fan chamber_fan and
    temperature_sensor chamber_temp); key narrows each to one setting ("max_temp").
    Values longer than 300 characters, such as macro bodies, are cut unless full=True. Keys that
    look like passwords or tokens are hidden."""
    r = await _req("GET", "/printer/objects/query", params={"configfile": "settings"}, timeout=30)
    settings = r.json()["result"]["status"]["configfile"]["settings"]
    return printerconfig.describe(settings, section, key, full)


RESTART_WAIT_S, RESTART_SETTLE_S = 90, 15


@mcp.tool()
@_serial
async def restart_firmware() -> str:
    """Restart Klipper and the printer's boards (FIRMWARE_RESTART), e.g. to clear a shutdown that
    status shows as "klipper: shutdown". Only when the user asks for it: the heaters go off and no
    axis stays homed. Refused while a print or a screen routine runs on a printer that is ready."""
    global _running
    q = await _query("webhooks", "print_stats", "idle_timeout")
    if (q.get("webhooks") or {}).get("state") == "ready":
        if q["print_stats"]["state"] in ("printing", "paused"):
            return "refused: a print is active and Klipper is fine; cancel the print first if it has to go"
        if _busy({"ps": q["print_stats"], "s": q}):
            return BUSY
    await _req("POST", "/printer/firmware_restart", tries=1, timeout=30)
    _running = None
    sent, state, reason = time.monotonic(), "?", ""
    while time.monotonic() - sent < RESTART_WAIT_S:
        await asyncio.sleep(3)
        try:
            info = (await _req("GET", "/printer/info", tries=1, timeout=5)).json()["result"]
        except (RuntimeError, ValueError, KeyError):
            continue  # note: Klipper and Moonraker drop the connection while restarting
        state, reason = info.get("state", "?"), logs.klipper_reason(info.get("state_message", ""))
        if state == "ready":
            return "Klipper restarted and is ready; heaters are off and no axis is homed\n" + _format(
                await _state(None)
            )
        # note: right after the request Klipper can still report its old shutdown for a moment
        if state in ("error", "shutdown") and time.monotonic() - sent > RESTART_SETTLE_S:
            return f"Klipper restarted but is {state}" + (f": {reason}" if reason else "") + "; run diagnose"
    return (
        f"restart sent; Klipper wasn't ready after {RESTART_WAIT_S} s (last state: {state}); "
        "check the printer"
    )


PROJECT = Path(__file__).resolve().parents[2]
GO2RTC = "http://127.0.0.1:1984"


async def _go2rtc_up() -> bool:
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            return (await c.get(f"{GO2RTC}/api")).status_code == 200
    except httpx.HTTPError:
        return False


@mcp.tool()
async def light(on: bool) -> str:
    """Turn the K2 chamber light on or off."""
    st = _cr_store(await creality_set(HOST, lightSw=1 if on else 0))
    return f"light is {'on' if st.get('lightSw') else 'off'}"


@mcp.tool()
async def snapshot(
    max_width: int = 1024,
    keep_light: bool = False,
    zoom: float = 1.0,
    cx: float = 0.5,
    cy: float = 0.5,
    inspect: bool = False,
) -> Image | str:
    """Current camera frame from the K2. Turns the chamber light on for the shot and back off
    afterwards unless it was already on or keep_light=True. Starts the local go2rtc bridge if needed.
    zoom (1–6) crops around (cx, cy), given as fractions of the frame (0,0 = top-left); the camera
    looks across the bed from the front, so the plate centre sits around cx 0.5, cy 0.5.
    inspect=True, after a print, first brings the bed up into view (the K2 lowers it at the end)
    and puts it back after the shot. It only moves when idle with Z homed, and keeps the nozzle at
    least the last print's height plus 15 mm above the bed; it refuses unless that height is
    confirmed by the slicer's header and the file is unchanged since it printed.
    It assumes the last print is what is on the bed."""
    if not inspect:
        return await _photo(max_width, keep_light, zoom, cx, cy)
    async with _lock:
        plan = await _inspect_plan()
        if isinstance(plan, str):
            return plan
        z_from, z_to, why, relative = plan
        frame: Image | str = "no photo taken"
        try:
            # important: the bed only ever moves up to z_to, which keeps the part's full height plus
            # INSPECT_MARGIN_MM clear of the nozzle
            if await _gcode(f"G90\nG1 Z{z_to:.1f} F{INSPECT_FEED}\nM400", 120) is None:
                frame = f"the bed was still moving to Z{z_to:.1f} after 2 minutes; check the printer"
            else:
                frame = await _photo(max_width, keep_light, zoom, cx, cy)
        finally:
            # important: put the bed back even if the call is cancelled or the photo fails
            with anyio.CancelScope(shield=True):
                back = await _inspect_restore(z_from, z_to, relative)
    if isinstance(frame, str):
        return f"{frame} (bed raised to Z{z_to:.1f} because {why}; {back})"
    return frame if back.startswith("bed moved back") else f"photo taken, but {back}"


async def _inspect_restore(z_from: float, z_to: float, relative: bool) -> str:
    """Move the bed back after an inspection photo, unless a print or screen routine started meanwhile."""
    try:
        st, refusal = await _idle_state()
        if st["ps"]["state"] in ("printing", "paused"):
            return f"a print started, so the bed stays where the print put it (not back to Z{z_from:.1f})"
        if refusal:
            return f"bed left at about Z{z_to:.1f}, not moved back to Z{z_from:.1f}: {refusal}"
        script = f"G90\nG1 Z{z_from:.1f} F{INSPECT_FEED}\nM400" + ("\nG91" if relative else "")
        if await _gcode(script, 120) is None:
            return f"the bed may still be moving back to Z{z_from:.1f}; check the printer"
    except Exception as e:  # noqa: BLE001 - report, never hide where the bed is
        return f"bed left at about Z{z_to:.1f}: moving it back to Z{z_from:.1f} failed ({e})"
    return f"bed moved back to Z{z_from:.1f}"


# note: how close to the nozzle inspect brings the bed: the part's height plus this margin, and
# never nearer than INSPECT_MIN_Z (a nozzle-to-bed distance where the plate fills the view)
INSPECT_MARGIN_MM, INSPECT_MIN_Z, INSPECT_FEED = 15.0, 50.0, 600
INSPECT_MIN_GAIN_MM, INSPECT_AGREE_MM, INSPECT_MIN_HEIGHT = 10.0, 2.0, 1.0
FINISHED = ("completed", "cancelled", "error")
MAX_Z_HEADER = re.compile(rb"^; max_z_height: ([\d.]+)", re.MULTILINE)


async def _header_height(name: str) -> float | None:
    """OrcaSlicer's own '; max_z_height:' from the top of a file on the printer."""
    r = await _req(
        "GET",
        f"/server/files/gcodes/{httpx.URL(name).raw_path.decode()}",
        tries=2,
        headers={"Range": "bytes=0-16383"},
    )
    m = MAX_Z_HEADER.search(r.content[:16384])
    return float(m.group(1)) if m else None


async def _part_height(st: dict) -> tuple[float, str] | str:
    """Height of the part on the bed and the file it came from, or why that isn't known for sure.

    The part is taken to be the last finished print. Its height must come from the slicer's own
    header and agree with Moonraker's figures, and the file must not have changed since it printed.
    """
    try:
        r = await _req("GET", "/server/history/list", params={"limit": 1, "order": "desc"}, tries=2)
        jobs = r.json()["result"]["jobs"]
    except (RuntimeError, KeyError, ValueError) as e:
        return f"can't read the print history ({e})"
    if not jobs:
        return "there is no print in the history"
    job = jobs[0]
    name, status = job.get("filename", ""), job.get("status", "")
    current = st["ps"].get("filename") or ""
    if current and current != name:
        return f"the printer has {current} loaded but the last print in the history is {name}"
    if status not in FINISHED:
        return f"the last print ({name}) is {status or 'in an unknown state'}"
    then = job.get("metadata") or {}
    now = await _metadata(name)
    if not now:
        return f"{name} is no longer on the printer, so its height can't be checked"
    if then.get("modified") and now.get("modified") != then.get("modified"):
        return f"{name} was replaced after it printed, so its height may not be the part's"
    try:
        header = await _header_height(name)
    except RuntimeError as e:
        return f"can't read {name} from the printer ({e})"
    if header is None:
        return f"{name} has no '; max_z_height:' line from the slicer"
    others = [float(v) for v in (then.get("object_height"), now.get("object_height")) if v]
    if any(abs(h - header) > INSPECT_AGREE_MM for h in others):
        seen = ", ".join(f"{h:g}" for h in others)
        return f"the heights for {name} disagree (slicer {header:g} mm, Moonraker {seen} mm)"
    height = max([header, *others])
    if height < INSPECT_MIN_HEIGHT:
        return f"{name} reports a height of {height:g} mm, which can't be right"
    return height, name


async def _inspect_plan() -> tuple[float, float, str, bool] | str:
    """(current Z, Z to raise the bed to, why, relative positioning on) or a refusal. Needs _lock."""
    st, refusal = await _idle_state()
    if st["ps"]["state"] in ("printing", "paused"):
        return "refused: a print is active; use snapshot() without inspect"
    if refusal:
        return refusal
    th = st["s"]["toolhead"]
    if "z" not in th.get("homed_axes", ""):
        return "refused: Z isn't homed, so the bed's position is unknown; use snapshot() without inspect"
    known = await _part_height(st)
    if isinstance(known, str):
        return f"refused: {known}, so the bed stays where it is; use snapshot() without inspect"
    height, name = known
    z_now = th["position"][2]
    z_to = max(height + INSPECT_MARGIN_MM, INSPECT_MIN_Z)
    if z_to > z_now - INSPECT_MIN_GAIN_MM:
        return (
            f"refused: {name} is {height:g} mm tall and the bed is at Z{z_now:.0f}; "
            f"raising it closer than Z{z_to:.0f} isn't safe, so it would gain little. "
            "Use snapshot() without inspect"
        )
    try:
        relative = not (await _query("gcode_move"))["gcode_move"].get("absolute_coordinates", True)
    except (RuntimeError, KeyError):
        relative = False
    return z_now, z_to, f"{name} is {height:g} mm tall", relative


# note: one photo at a time, so two never fight over the chamber light
_light_lock = asyncio.Lock()


async def _photo(max_width: int, keep_light: bool, zoom: float, cx: float, cy: float) -> Image | str:
    async with _light_lock:
        return await _photo_lit(max_width, keep_light, zoom, cx, cy)


async def _photo_lit(max_width: int, keep_light: bool, zoom: float, cx: float, cy: float) -> Image | str:
    light_was_on = True
    try:
        # note: fresh, not the cached status: someone may have just switched the light at the screen
        light_was_on = bool((await _cr(max_age=0)).get("lightSw", False))
        if not light_was_on:
            _cr_store(await creality_set(HOST, lightSw=1))
    except CREALITY_ERRORS:  # note: the light is a nicety; still take the frame
        light_was_on = True
    try:
        return await _grab_frame(max_width, zoom, cx, cy)
    finally:
        if not light_was_on and not keep_light:
            with contextlib.suppress(*CREALITY_ERRORS), anyio.CancelScope(shield=True):
                _cr_store(await creality_set(HOST, lightSw=0))


async def _grab_frame(max_width: int, zoom: float = 1.0, cx: float = 0.5, cy: float = 0.5) -> Image | str:
    """One frame via the local go2rtc bridge (the K2 camera only speaks WebRTC)."""
    if not await _go2rtc_up():
        exe, cfg = PROJECT / "bin" / "go2rtc", PROJECT / "go2rtc.yaml"
        if not exe.exists():
            return f"camera bridge missing: expected {exe}"
        subprocess.Popen(  # noqa: ASYNC220 - detached background bridge, returns immediately
            [str(exe), "-config", str(cfg)],
            cwd=PROJECT,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(20):
            await asyncio.sleep(0.5)
            if await _go2rtc_up():
                break
        else:
            return "camera bridge didn't start"
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.get(f"{GO2RTC}/api/frame.mp4", params={"src": "k2"})
            r.raise_for_status()
    except httpx.HTTPError as e:
        return f"no frame from camera: {e}"
    import av
    from PIL import Image as PILImage

    with av.open(io.BytesIO(r.content), mode="r") as box:
        frame = next(box.decode(video=0), None)
    if frame is None:
        return "camera returned no decodable frame"
    img = frame.to_image()
    zoom = min(max(zoom, 1.0), 6.0)
    if zoom > 1:
        w, h = img.width / zoom, img.height / zoom
        left = min(max(cx * img.width - w / 2, 0), img.width - w)
        top = min(max(cy * img.height - h / 2, 0), img.height - h)
        img = img.crop((round(left), round(top), round(left + w), round(top + h)))
        img = img.resize((max_width, round(img.height * max_width / img.width)), PILImage.Resampling.LANCZOS)
    elif img.width > max_width:
        img = img.resize((max_width, round(img.height * max_width / img.width)), PILImage.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    return Image(data=buf.getvalue(), format="jpeg")


VIDEO_DIR = Path(os.environ.get("K2_VIDEO_DIR", "~/Videos/k2-timelapses")).expanduser()


async def _videos() -> list[dict]:
    cr = await creality(HOST, "reqElapseVideoList", listen=5)
    return sorted(cr.get("elapseVideoList") or [], key=lambda v: v.get("starttime", 0), reverse=True)


@mcp.tool()
async def timelapses(limit: int = 10) -> str:
    """Timelapse videos stored on the printer (newest first) with their ids."""
    vids = (await _videos())[:limit]
    if not vids:
        return "no timelapses on the printer"
    return "\n".join(
        f"{v['videoid']}  {v['dateTime']}  {v.get('duration', 0)}s video  "
        f"{v.get('size', 0) / 1e6:.0f} MB  print {_hms(v.get('printtime'))}  {v.get('gcodename')}"
        for v in vids
    )


@mcp.tool()
async def download_timelapse(video_id: str = "latest") -> str:
    """Download a timelapse to ~/Videos/k2-timelapses (video_id from timelapses(), or 'latest')."""
    vids = await _videos()
    v = (
        vids[0]
        if video_id == "latest" and vids
        else next((x for x in vids if x["videoid"] == video_id), None)
    )
    if not v:
        return f"no timelapse with id {video_id}"
    stem = re.sub(r"[^\w+.-]+", "_", Path(v.get("gcodename") or v["videoname"]).stem)
    dest = VIDEO_DIR / f"{v['dateTime'][:16].replace(' ', '_').replace(':', '')}_{stem}.mp4"
    if dest.exists() and dest.stat().st_size == v.get("size"):
        return f"already downloaded: {dest}"
    VIDEO_DIR.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    url = f"http://{HOST}/downloads/video/{v['videoname']}"
    async with (
        httpx.AsyncClient(timeout=httpx.Timeout(60, read=120)) as c,
        c.stream("GET", url) as r,
    ):
        r.raise_for_status()
        with tmp.open("wb") as fh:
            async for chunk in r.aiter_bytes(1 << 20):
                fh.write(chunk)
    if v.get("size") and tmp.stat().st_size != v["size"]:
        return f"incomplete download ({tmp.stat().st_size} of {v['size']} bytes), kept at {tmp}"
    tmp.rename(dest)
    return f"saved {dest} ({dest.stat().st_size / 1e6:.0f} MB, {v.get('duration')}s)"


@mcp.tool()
async def heat(
    bed: float | None = None,
    nozzle: float | None = None,
    wait: bool = False,
    timeout_min: float = 10,
    home: bool = False,
    hot_home: bool = False,
) -> str:
    """Set bed and/or nozzle target °C (0 = off). wait=True then blocks until every heater with a
    target is within 1 °C of it (at most timeout_min), as wait(until='hot') does; for a soaked bed
    use wait(until='bed_soaked').
    home=True first homes any axis that isn't homed, while the nozzle is still below 150°C (a hot,
    oozing tip throws off the K2's Z probe), so later move, move_bed and raise_bed calls just
    work. Start hands-on work with it: the head travels fast and the bed rises to the nozzle, so
    only pass it once the user's hands are clear of the printer. hot_home=True, only after the
    user accepts it, homes Z with a hotter nozzle anyway: it is wiped at the purge spot first,
    and the home may be slightly less accurate or leave a small blob on the plate."""
    out = await _set_heat(bed, nozzle, home, hot_home)
    if not wait or out.startswith(("refused", "nothing")) or not (bed or nozzle):
        return out
    # note: waits outside _lock, so turning a heater off or cancelling still goes through meanwhile
    return out.split("\n")[0] + "\n" + await _wait_for("hot", timeout_min)


@_serial
async def _set_heat(
    bed: float | None, nozzle: float | None, home: bool = False, hot_home: bool = False
) -> str:
    cmds = []
    if bed is not None:
        if not 0 <= bed <= MAX_BED:
            return f"refused: bed must be 0–{MAX_BED}"
        cmds.append(f"M140 S{bed:g}")
    if nozzle is not None:
        if not 0 <= nozzle <= MAX_NOZZLE:
            return f"refused: nozzle must be 0–{MAX_NOZZLE}"
        cmds.append(f"M104 S{nozzle:g}")
    if not cmds:
        return "nothing to do"
    homed = ""
    if bed or nozzle or home:
        st, refusal = await _idle_state()
        if refusal:
            return refusal
        if home:
            why, homed = await _home_missing(st, "xyz", hot_home)
            if why:
                return why
    await _gcode("\n".join(cmds))
    return homed + "set: " + ", ".join(cmds) + "\n" + _format(await _state(cr_age=None))


async def _home_missing(st: dict, need: str, hot_home: bool) -> tuple[str | None, str]:
    """Home the axes in `need` that aren't homed: (refusal, note such as "homed, then ").
    Z with a nozzle at or above MOISTURE_HOME_MAX_C needs hot_home; the nozzle is wiped first."""
    th = st["s"]["toolhead"]
    missing = set(need) - set(th.get("homed_axes", ""))
    if not missing:
        return None, ""
    if st["ps"]["state"] in ("printing", "paused"):
        return "refused: a print is active", ""
    note = "homed"
    hot = st["s"]["extruder"]["temperature"]
    try:
        if "z" in missing and hot >= MOISTURE_HOME_MAX_C:
            if not hot_home:
                return f"refused: Z isn't homed and {HOT_HOME.format(hot=hot)}", ""
            # note: the wipe travels to the purge spot, so X and Y have to be homed for it
            if missing & {"x", "y"}:
                if await _gcode("G28 X Y", 180) is None:
                    return "homing X and Y was still running after 3 minutes; check the printer", ""
                missing -= {"x", "y"}
            try:
                done = await _gcode(WIPE, 120)
                note = "wiped the nozzle and homed hot" if done is not None else "homed hot"
            except RuntimeError as e:
                note = f"homed hot (the nozzle wipe failed: {e})"
        cmd = "G28 Z" if missing == {"z"} else "G28" if "z" in missing else "G28 X Y"
        if await _gcode(cmd, 180) is None:
            return "homing was still running after 3 minutes; check the printer", ""
    except RuntimeError as e:
        return f"refused: homing failed ({e})", ""
    return None, note + ", then "


HOME_HINT = "pass home=True to home first (the head moves fast, so hands out of the printer)"


async def _home(axes: str) -> str | None:
    """Home `axes` ("" = all); None when done, else why it didn't finish."""
    if await _gcode(f"G28 {axes}".strip(), 180) is None:
        return f"homing: {STILL_RUNNING}"
    return None


@mcp.tool()
@_serial
async def move_bed(z: float, home: bool = False) -> str:
    """Move the bed to absolute Z mm (bigger = further from nozzle). Only when idle.
    Needs all axes homed; home=True homes them first (the head travels to a corner and the
    bed rises to the nozzle), so only pass it once the user's hands are clear of the printer."""
    st, refusal = await _idle_state()
    if st["ps"]["state"] in ("printing", "paused"):
        return "refused: a print is active"
    if refusal:
        return refusal
    if not 0 <= z <= 250:
        return "refused: z must be 0–250"
    homed = ""
    if "z" not in st["s"]["toolhead"].get("homed_axes", ""):
        if not home:
            return f"refused: Z not homed; {HOME_HINT}"
        if why := await _home(""):
            return why
        homed = "homed, then "
    if await _gcode(f"G90\nG1 Z{z:g} F600") is None:
        return f"moving bed to Z{z:g}: {STILL_RUNNING}"
    return f"{homed}moved bed to Z{z:g}"


SPOTS = {
    "front-left": ("min", "min"),
    "front": ("mid", "min"),
    "front-right": ("max", "min"),
    "left": ("min", None),
    "center": ("mid", "mid"),
    "right": ("max", None),
    "back-left": ("min", "max"),
    "back": ("mid", "max"),
    "back-right": ("max", "max"),
}
EDGE_MM = 5


def _spot(where: str | None, lo: float, hi: float, now: float) -> float:
    return {
        "min": lo + EDGE_MM,
        "mid": (lo + hi) / 2,
        "max": hi - EDGE_MM,
        None: now,
    }[where]


@mcp.tool()
@_serial
async def move(spot: str = "", x: float | None = None, y: float | None = None, home: bool = False) -> str:
    """Move the toolhead when no print is running, e.g. to reach the hotend or clear a jam.
    spot: front-left | front | front-right | left | center | right | back-left | back | back-right
    (front = towards the door). Or give absolute x and/or y mm. Needs X and Y homed;
    home=True homes them first (the head travels fast to a corner), so only pass it once the
    user's hands are clear of the printer."""
    st, refusal = await _idle_state()
    if st["ps"]["state"] == "printing":
        return "refused: a print is running (pause it first)"
    if refusal:
        return refusal
    if spot and spot not in SPOTS:
        return f"refused: unknown spot {spot!r}; use one of {', '.join(SPOTS)}"
    if not spot and x is None and y is None:
        return "nothing to do: give a spot or x/y"
    th = st["s"]["toolhead"]
    homed = ""
    if not {"x", "y"} <= set(th.get("homed_axes", "")):
        if not home:
            return f"refused: X and Y not homed; {HOME_HINT}"
        if why := await _home("X Y"):
            return why
        st, refusal = await _idle_state()
        if refusal:
            return refusal
        th, homed = st["s"]["toolhead"], "homed, then "
    (x0, y0), (x1, y1) = th["axis_minimum"][:2], th["axis_maximum"][:2]
    pos = th["position"]
    if spot:
        sx, sy = SPOTS[spot]
        x, y = _spot(sx, x0, x1, pos[0]), _spot(sy, y0, y1, pos[1])
    x = pos[0] if x is None else x
    y = pos[1] if y is None else y
    if not (x0 <= x <= x1 and y0 <= y <= y1):
        return f"refused: ({x:g}, {y:g}) is outside X {x0:g}–{x1:g}, Y {y0:g}–{y1:g}"
    try:
        done = await _gcode(f"G90\nG1 X{x:.1f} Y{y:.1f} F3000\nM400", 60)
    except RuntimeError as e:
        if "home axis first" in str(e).lower():
            # note: the K2 only moves the head once Z is homed too
            return (
                f"{homed}refused by the printer: it needs every axis homed to move; heat(home=True) homes "
                "them (Z touches the nozzle to the bed, so the bed must be empty under it)"
            )
        return f"{homed}move failed: {e}"
    if done is None:
        return f"moving to X{x:.1f} Y{y:.1f}: {STILL_RUNNING}"
    return f"{homed}toolhead at X{x:.1f} Y{y:.1f}"


MAX_EXTRUDE_MM, MAX_EXTRUDE_SPEED = 100, 5


@mcp.tool()
@_serial
async def extrude(
    mm: float, speed: float = 1, photo: bool = False, raise_bed: bool = False, hot_home: bool = False
) -> list[Image | str] | str:
    """Push filament through a hot nozzle (negative mm retracts), e.g. to purge or clear a clog.
    Only when no print or screen routine is running and the nozzle is at its target.
    speed in mm/s (default 1, max 5). Stop at once if the user hears clicking: the nozzle is blocked.
    photo=True makes it a flow test: the nozzle moves to the bed centre where the camera sees it,
    the strand is cooled with the part fan and photographed (whole frame and close-up) and left
    hanging; the heater stays on. raise_bed=True (photo only, once the user confirms the bed is
    empty) brings the bed 30 mm under the nozzle first so the strand coils on the lit plate, and
    lowers it afterwards; with Z not homed that needs the nozzle below 150°C (heat(home=True)
    before heating avoids it), or hot_home=True once the user accepts homing hot (see heat)."""
    if not 0 < abs(mm) <= MAX_EXTRUDE_MM:
        return f"refused: mm must be non-zero and between -{MAX_EXTRUDE_MM} and {MAX_EXTRUDE_MM}"
    if not 0 < speed <= MAX_EXTRUDE_SPEED:
        return f"refused: speed must be above 0 and at most {MAX_EXTRUDE_SPEED} mm/s"
    if (photo or raise_bed) and mm < 0:
        return "refused: photo and raise_bed need a positive mm (a strand to look at)"
    if raise_bed and not photo:
        return "refused: raise_bed only goes with photo=True"
    st, refusal = await _idle_state()
    if st["ps"]["state"] == "printing":
        return "refused: a print is running"
    if refusal:
        return refusal
    ex = st["s"]["extruder"]
    if ex["target"] <= 0:
        return "refused: no nozzle target; heat it first (heat(nozzle=...) then wait(until='hot'))"
    if ex["temperature"] < ex["target"] - 5 or not ex.get("can_extrude", True):
        return (
            f"refused: nozzle at {ex['temperature']:.0f}°C, still heating to {ex['target']:.0f}°C "
            "(wait(until='hot'))"
        )
    if photo:
        return await _strand_test(ex["target"], mm, speed, raise_bed, False, False, FLOW_GUIDE, hot_home)
    script = (
        f"SAVE_GCODE_STATE NAME=k2mcp_extrude\nM83\nG1 E{mm:g} F{speed * 60:g}\nM400\n"
        "RESTORE_GCODE_STATE NAME=k2mcp_extrude"
    )
    verb = "extruded" if mm > 0 else "retracted"
    if await _gcode(script, abs(mm) / speed + 30) is None:
        return f"{verb} {abs(mm):g} mm: {STILL_RUNNING}"
    return f"{verb} {abs(mm):g} mm at {speed:g} mm/s, nozzle {ex['temperature']:.0f}°C"


# important: the firmware's BOX_LOAD_MATERIAL doesn't pass a slot on to its steps, so the slot
# would come from whatever the screen chose last; this runs the same steps itself with TNN on the
# two that take it, which is how the touchscreen's Load shows up in klippy.log.
CFS_LOAD_STEPS = (
    "BOX_LOAD_MATERIAL_HEATING",
    "BOX_LOAD_MATERIAL_CUT_MATERIAL",
    "BOX_LOAD_MATERIAL_RETRUDE_MATERIAL",
    "BOX_LOAD_MATERIAL_EXTRUDE_MATERIAL TNN={tnn}",
    "BOX_LOAD_MATERIAL_MATERIAL_FLUSH TNN={tnn}",
    "BOX_LOAD_MATERIAL_END",
)
CFS_UNLOAD = "BOX_QUIT_MATERIAL"
CFS_WAIT_S = 600
SLOT_RE = re.compile(r"^(?:T?([1-4]))?([A-D])$")


def _tnn(slot: str) -> str | None:
    """'A', '1A' or 'T1A' -> 'T1A' (unit 1 when none is given); None if it isn't a slot."""
    m = SLOT_RE.match(slot.strip().upper())
    return f"T{m.group(1) or '1'}{m.group(2)}" if m else None


def _slot_material(box: dict, tnn: str) -> str | None:
    """The material the CFS reports for a slot, None when the slot is empty or unknown."""
    for entry in box.get("same_material") or []:
        if len(entry) >= 4 and tnn in (entry[2] or []):
            return entry[3] or None
    u = box.get(tnn[:2]) or {}
    kinds = u.get("material_type") or []
    i = "ABCD".index(tnn[2])
    if i < len(kinds) and kinds[i] not in ("-1", None, ""):
        return "unknown material"
    return None


async def _cfs() -> tuple[dict, bool | None]:
    """The CFS status and whether the toolhead sensor sees filament."""
    q = await _query("box", "filament_switch_sensor filament_sensor")
    return q.get("box") or {}, (q.get("filament_switch_sensor filament_sensor") or {}).get(
        "filament_detected"
    )


async def _cfs_ready() -> str | None:
    st, refusal = await _idle_state()
    if st["ps"]["state"] in ("printing", "paused"):
        return "refused: a print is active"
    return refusal


@mcp.tool()
@_serial
async def load(slot: str) -> str:
    """Load a CFS slot to the toolhead, as the touchscreen's Load does: heat, cut and pull back
    whatever is loaded, feed the slot, flush the old colour out at the purge spot, park.
    slot: A-D on the first CFS, or 2B / T2B for another unit. Takes a few minutes. Refuses during
    a print or a screen routine, or when the CFS reports the slot empty."""
    tnn = _tnn(slot)
    if not tnn:
        return f"refused: {slot!r} isn't a CFS slot; use A-D, or 1A-4D for a unit"
    if refusal := await _cfs_ready():
        return refusal
    box, _ = await _cfs()
    if box.get("state") not in (None, "connect"):
        return f"refused: the CFS isn't connected (state {box.get('state')!r})"
    material = _slot_material(box, tnn)
    if material is None:
        return f"refused: the CFS reports no filament in {tnn}"
    script = "\n".join(step.format(tnn=tnn) for step in CFS_LOAD_STEPS)
    try:
        done = await _gcode(script, CFS_WAIT_S)
    except RuntimeError as e:
        return f"load of {tnn} failed: {e}. Check the printer's screen before trying again"
    if done is None:
        return f"loading {tnn}: still running after {CFS_WAIT_S // 60} minutes; check the printer's screen"
    box, sensed = await _cfs()
    now = (box.get(tnn[:2]) or {}).get("filament")
    if sensed is False:
        return f"load of {tnn} finished but the toolhead sensor sees no filament; check the printer"
    if now and now != tnn[2]:
        return f"load finished but the CFS reports slot {now} loaded, not {tnn[2]}; check the printer"
    return f"loaded {tnn} ({material}) to the toolhead\n" + _format(await _state(cr_age=None))


@mcp.tool()
@_serial
async def unload() -> str:
    """Unload the filament from the toolhead back into the CFS, as the touchscreen's Unload does:
    heat, cut, pull it back, park. Refuses during a print or a screen routine, or when the
    toolhead sensor sees no filament."""
    if refusal := await _cfs_ready():
        return refusal
    _, sensed = await _cfs()
    if sensed is False:
        return "nothing to unload: the toolhead sensor sees no filament"
    try:
        done = await _gcode(CFS_UNLOAD, CFS_WAIT_S)
    except RuntimeError as e:
        return f"unload failed: {e}. Check the printer's screen before trying again"
    if done is None:
        return f"unloading: still running after {CFS_WAIT_S // 60} minutes; check the printer's screen"
    _, sensed = await _cfs()
    if sensed:
        return "unload finished but the toolhead sensor still sees filament; check the printer"
    return "unloaded the toolhead\n" + _format(await _state(cr_age=None))


# note: where the nozzle tip sits in the camera frame with the head at the bed centre, and the
# crop that shows it with a test strand hanging below it (measured on a K2 with the stock camera)
STRAND_VIEW = {"cx": 0.49, "cy": 0.58, "zoom": 2.5}
MOISTURE_MAX_MM, MOISTURE_MIN_C = 100, 180
CLEAN_MIN_C = 180  # note: below this the plastic on the nozzle is too stiff to wipe off
WIPE = "BOX_GO_TO_EXTRUDE_POS\nBOX_NOZZLE_CLEAN"
# note: raise_bed brings the bed this close under the nozzle so the strand coils onto the lit plate;
# Z is homed only while the nozzle is below MOISTURE_HOME_MAX_C, since a hot, oozing tip upsets the
# K2's bed probe; without a known Z to return to, the bed goes back down to MOISTURE_PARK_Z
MOISTURE_BED_Z, MOISTURE_HOME_MAX_C, MOISTURE_PARK_Z = 30.0, 150.0, 100.0
HOT_HOME = (
    "the nozzle is at {hot:.0f}°C: homing Z this hot may leave a blob on the plate and home "
    "slightly less accurately. Ask the user: pass hot_home=True if they accept (the nozzle is "
    "wiped first), or turn the heater off, let it cool below 150°C, then heat(..., home=True)"
)
MOISTURE_GUIDE = (
    "Listen: popping, crackling or hissing while it came out means the filament is wet. "
    "Look: bubbles, pits or a frothy, uneven strand mean wet; a smooth, even strand that is solid "
    "where you snap it means dry (carbon-fibre filament is always matte, so ignore shine)."
)

FLOW_GUIDE = (
    "Look: a smooth strand of even thickness that came out steadily means the extruder feeds well. "
    "Thin or lumpy stretches, gaps, or a strand that kinks and bunches mean slipping (worn or "
    "loose drive gears, a missing bearing, low tension) or a partial clog. Ask the user whether "
    "they heard clicking: that is the gears skipping. The strand is left hanging: pull it off."
)


async def _filament_at_toolhead() -> bool | None:
    try:
        q = await _query("filament_switch_sensor filament_sensor")
        return q["filament_switch_sensor filament_sensor"].get("filament_detected")
    except (RuntimeError, KeyError):
        return None


def _moisture_temp(filament: str, nozzle: float | None) -> float | str:
    if nozzle is not None:
        return nozzle
    if not filament:
        return "refused: give nozzle= (the filament's print temperature) or a calibrated filament="
    try:
        records, _ = calib.load_checked()
    except RuntimeError as e:
        return f"refused: {e}"
    rec = records.get(filament)
    t = (rec or {}).get("values", {}).get("nozzle") if rec else None
    if t is None:
        return f"refused: no calibrated nozzle temperature for {filament!r}; give nozzle="
    return float(t)


@mcp.tool()
async def moisture_test(
    filament: str = "",
    nozzle: float | None = None,
    mm: float = 50,
    speed: float = 2,
    clean: bool = True,
    raise_bed: bool = False,
    hot_home: bool = False,
) -> list[Image | str] | str:
    """Check whether the loaded filament is wet: heats to its print temperature, moves the nozzle
    to the bed centre where the camera sees it, slowly pushes out a test strand, cools it with the
    part fan and photographs it. Then (clean=True) the nozzle goes to the purge spot, is wiped by
    the printer's own cleaning routine and the heater is turned off.
    nozzle = °C, or filament = a preset with a calibrated nozzle temperature. mm (max 100) at
    speed mm/s (max 5; slow makes popping easier to hear). The filament must already be loaded
    to the toolhead. Tell the user first so they can listen at the nozzle.
    raise_bed=True, only once the user confirms the bed is empty, brings the bed up to
    30 mm under the nozzle so the strand lands on the plate where it shows up better, and moves it
    back down afterwards. If Z isn't homed it homes Z first, which needs the nozzle below 150°C
    or hot_home=True once the user accepts homing hot (see heat)."""
    if not 0 < mm <= MOISTURE_MAX_MM:
        return f"refused: mm must be above 0 and at most {MOISTURE_MAX_MM}"
    if not 0 < speed <= MAX_EXTRUDE_SPEED:
        return f"refused: speed must be above 0 and at most {MAX_EXTRUDE_SPEED} mm/s"
    temp = _moisture_temp(filament, nozzle)
    if isinstance(temp, str):
        return temp
    if not MOISTURE_MIN_C <= temp <= MAX_NOZZLE:
        return f"refused: nozzle must be {MOISTURE_MIN_C}–{MAX_NOZZLE}°C"
    async with _lock:
        return await _strand_test(temp, mm, speed, raise_bed, clean, True, MOISTURE_GUIDE, hot_home)


async def _strand_test(
    temp: float,
    mm: float,
    speed: float,
    raise_bed: bool,
    clean: bool,
    heater_off: bool,
    guide: str,
    hot_home: bool = False,
) -> list[Image | str] | str:
    """Push a strand out at the bed centre, cool and photograph it, then tidy up. Needs _lock."""
    st, refusal = await _idle_state()
    if st["ps"]["state"] in ("printing", "paused"):
        return "refused: a print is active"
    if refusal:
        return refusal
    th = st["s"]["toolhead"]
    if not {"x", "y"} <= set(th.get("homed_axes", "")):
        return "refused: X and Y not homed (home first with gcode('G28 X Y'))"
    if await _filament_at_toolhead() is False:
        return "refused: the toolhead sensor sees no filament; load the slot first"
    (x0, y0), (x1, y1) = th["axis_minimum"][:2], th["axis_maximum"][:2]
    x, y = (x0 + x1) / 2, (y0 + y1) / 2
    out: list[Image | str] = []
    extruded = False
    bed_back: float | None = None
    if raise_bed:
        z_homed = "z" in th.get("homed_axes", "")
        if not z_homed:
            why, _ = await _home_missing(st, "z", hot_home)
            if why:
                return why + (", or run without raise_bed" if "Z isn't homed" in why else "")
            th = (await _query("toolhead"))["toolhead"]
        z_now = th["position"][2]
        bed_back = z_now if z_homed else max(z_now, MOISTURE_PARK_Z)
    try:
        if bed_back is not None:
            # important: the bed only comes up because the user said it is empty
            await _gcode(f"G90\nG1 X{x:.1f} Y{y:.1f} F3000\nG1 Z{MOISTURE_BED_Z:g} F600\nM400", 120)
        if await _gcode(f"M109 S{temp:g}", 600) is None:
            out.append(f"the nozzle hadn't reached {temp:g}°C after 10 minutes; check the printer")
            return out
        await _gcode(f"G90\nG1 X{x:.1f} Y{y:.1f} F3000\nM400", 60)
        script = (
            f"SAVE_GCODE_STATE NAME=k2mcp_moisture\nM83\nG1 E{mm:g} F{speed * 60:g}\nM400\n"
            "RESTORE_GCODE_STATE NAME=k2mcp_moisture"
        )
        extruded = True
        if await _gcode(script, mm / speed + 30) is None:
            out.append(f"the test extrude was still running after {mm / speed + 30:.0f} s; check the printer")
            return out
        # note: the same 4 s part-fan blast the firmware's EXTRUDE_TEST uses to set the strand
        await _gcode("SET_PIN PIN=fan0 VALUE=255\nG4 P4000\nSET_PIN PIN=fan0 VALUE=0", 30)
        where = f", bed {MOISTURE_BED_Z:g} mm below" if bed_back is not None else ""
        out.append(f"pushed out {mm:g} mm at {speed:g} mm/s, {temp:g}°C, nozzle at the bed centre{where}")
        out.append(await _photo(1024, False, 1, 0.5, 0.5))
        out.append(await _photo(1024, False, **STRAND_VIEW))
    finally:
        with anyio.CancelScope(shield=True):
            # note: lower the bed first so the trip to the purge spot has the usual clearance
            if bed_back is not None:
                out.append(await _moisture_bed_back(bed_back))
            out.append(await _moisture_cleanup(clean and extruded, heater_off))
    out.append(guide)
    out.append(_format(await _state()))
    return out


async def _moisture_bed_back(z: float) -> str:
    """Lower the bed again after raise_bed; moving away from the nozzle is always safe."""
    try:
        if await _gcode(f"G90\nG1 Z{z:.1f} F600\nM400", 120) is None:
            return f"the bed may still be moving down to Z{z:.1f}"
    except RuntimeError as e:
        return f"bed left about {MOISTURE_BED_Z:g} mm under the nozzle: lowering it failed ({e})"
    return f"bed lowered to Z{z:.1f}"


async def _moisture_cleanup(wipe: bool, heater_off: bool = True) -> str:
    """Wipe the strand off at the purge spot (the firmware's own moves); turn the heater off."""
    notes = []
    if wipe:
        try:
            done = await _gcode(WIPE, 120)
            notes.append(
                "nozzle wiped at the purge spot" if done is not None else f"nozzle wipe: {STILL_RUNNING}"
            )
        except RuntimeError as e:
            notes.append(f"nozzle wipe failed ({e}); the strand may still hang from the nozzle")
    else:
        notes.append("no nozzle wipe")
    if not heater_off:
        return "; ".join(notes)
    try:
        await _gcode("M104 S0", 15)
        notes.append("heater off")
    except RuntimeError as e:
        notes.append(f"turning the heater off failed ({e}); turn it off at the screen")
    return "; ".join(notes)


@mcp.tool()
@_serial
async def clean_nozzle(nozzle: float | None = None, filament: str = "") -> str:
    """Wipe the nozzle on the printer's silicone wiper at the purge spot, with the firmware's own
    routine (BOX_GO_TO_EXTRUDE_POS + BOX_NOZZLE_CLEAN, the wipe a print starts with), e.g. after
    a test strand or before a print. Only when no print or screen routine runs and X and Y are
    homed. A nozzle already at 180°C or more is wiped as it is and its heater left alone; a cooler
    one is first heated to nozzle °C (or the calibrated temperature of filament=) and turned off
    again afterwards. It only wipes off soft ooze: hard or burnt buildup needs a brass brush on the
    hot nozzle, which the user does by hand."""
    st, refusal = await _idle_state()
    if st["ps"]["state"] in ("printing", "paused"):
        return "refused: a print is active"
    if refusal:
        return refusal
    if set("xyz") - set(st["s"]["toolhead"].get("homed_axes", "")):
        # important: the wipe's travel to the purge spot relies on a real home of every axis
        return "refused: every axis must be homed first (heat(home=True) homes them; Z touches the bed)"
    hot = st["s"]["extruder"]["temperature"]
    heated = None
    if hot < CLEAN_MIN_C:
        temp = _moisture_temp(filament, nozzle)
        if isinstance(temp, str):
            return temp.replace("refused:", f"refused: the nozzle is {hot:.0f}°C, too cool to wipe;", 1)
        if not CLEAN_MIN_C <= temp <= MAX_NOZZLE:
            return f"refused: nozzle must be {CLEAN_MIN_C}–{MAX_NOZZLE}°C"
        heated = temp
    notes = []
    try:
        if heated is not None and await _gcode(f"M109 S{heated:g}", 600) is None:
            return f"the nozzle hadn't reached {heated:g}°C after 10 minutes; check the printer"
        try:
            done = await _gcode(WIPE, 120)
        except RuntimeError as e:
            return f"nozzle wipe failed ({e})"
        notes.append(
            "nozzle wiped at the purge spot" if done is not None else f"nozzle wipe: {STILL_RUNNING}"
        )
    finally:
        if heated is not None:
            with anyio.CancelScope(shield=True):
                try:
                    await _gcode("M104 S0", 15)
                    notes.append(f"heated to {heated:g}°C for it, heater off again")
                except RuntimeError as e:
                    notes.append(f"turning the heater off failed ({e}); turn it off at the screen")
    return "; ".join(notes)


@mcp.tool()
@_serial
async def pause() -> str:
    """Pause the running print."""
    return await _send("PAUSE", 20)


@mcp.tool()
@_serial
async def resume() -> str:
    """Resume a paused print (e.g. after inserting a blade/magnet at a planned pause).
    The K2 reheats and purges first, so this usually returns before printing restarts."""
    return await _send("RESUME", 20)


@mcp.tool()
@_serial
async def cancel(confirm: bool = False) -> str:
    """Cancel the print. Requires confirm=True; only after the user explicitly asks."""
    if not confirm:
        return "not cancelled: pass confirm=True once the user has asked to cancel"
    return await _send("CANCEL_PRINT", 20)


@mcp.tool()
@_serial
async def gcode(script: str) -> str:
    """Run raw G-code / Klipper commands (newline-separated). Config-changing commands are blocked.
    Prefer move, extrude, heat and move_bed: they check the printer is idle and in range."""
    up = script.upper()
    if any(b in up for b in BLOCKED_GCODE):
        return f"refused: contains one of {BLOCKED_GCODE}"
    if any(b in up for b in POSITION_GCODE):
        return (
            f"refused: {', '.join(b for b in POSITION_GCODE if b in up)} would set or bypass a position the "
            "printer hasn't measured; home instead (move(home=True), heat(home=True)) or have the user move "
            "the head by hand with the motors off"
        )
    result = await _gcode(script)
    return f"result: {result}" if result is not None else STILL_RUNNING


@mcp.tool()
async def wait(until: str = "change", timeout_min: float = 20, soak_min: float = 15, layer: int = 0) -> str:
    """Block until an event, then return status.
    until: hot | bed_soaked | first_layer | layer | paused | done | change.
    layer = the print has reached layer `layer` (the printer's own count, as status shows it).
    hot = every heater with a target (nozzle, bed) is within 1 °C of it.
    Always returns early if the print errors, pauses, is cancelled or finishes. Max 55 min per call."""
    if until == "layer" and layer < 1:
        return "refused: until='layer' needs layer=N (1 or more)"
    deadline = time.monotonic() + min(timeout_min, 55) * 60
    start = await _state(cr_age=None)
    s0 = start["ps"]["state"]
    reached_at = None
    misses = 0
    layer2_file, layer2 = None, None
    while time.monotonic() < deadline:
        try:
            st = await _state(cr_age=None)
            misses = 0
        except RuntimeError:
            misses += 1
            if misses >= 8:
                return "lost contact with the printer for several minutes"
            await asyncio.sleep(20)
            continue
        ps, s = st["ps"], st["s"]
        state = ps["state"]
        why = None
        if state in ("error", "cancelled") and state != s0:
            why = f"print {state}"
        elif state == "complete" and s0 != "complete":
            why = "print finished"
        elif state == "paused" and s0 != "paused":
            why = "print paused"
        elif until == "change" and state != s0:
            why = f"state {s0} → {state}"
        elif until == "first_layer" and state == "printing":
            if ps.get("filename") != layer2_file:
                layer2_file = ps.get("filename")
                layer2 = await layer_offset(BASE, layer2_file)
                if layer2 is None:
                    return "can't find layer markers in this file; use status() to follow it\n" + _format(st)
            if layer2 is not None and (s["virtual_sdcard"].get("file_position") or 0) >= layer2:
                why = "first layer done"
        elif until == "layer" and state == "printing":
            # note: the K2 leaves print_stats.info.current_layer empty; the layer comes from Creality's status
            now = int(
                (await _cr(max_age=20)).get("layer") or (ps.get("info") or {}).get("current_layer") or 0
            )
            if now >= layer:
                why = f"layer {now} reached"
        elif until == "bed_soaked":
            bed = s["heater_bed"]
            if bed["target"] <= 0:
                why = "bed target is off"
            elif bed["temperature"] >= bed["target"] - 1:
                reached_at = reached_at or time.monotonic()
                if time.monotonic() - reached_at >= soak_min * 60:
                    why = f"bed held {bed['target']:.0f}°C for {soak_min:g} min"
            if state == "printing":
                why = "print started"
        elif until == "hot":
            heaters = {"nozzle": s["extruder"], "bed": s["heater_bed"]}
            on = {k: h for k, h in heaters.items() if h["target"] > 0}
            if not on:
                why = "no heater has a target"
            elif all(h["temperature"] >= h["target"] - 1 for h in on.values()):
                why = " and ".join(f"{k} at {h['target']:.0f}°C" for k, h in on.items())
        if why:
            st["cr"] = await _cr()
            return f"{why} ({time.strftime('%H:%M')})\n" + _format(st)
        await asyncio.sleep(5 if until == "hot" else 30)
    return f"timeout, still waiting for {until} ({time.strftime('%H:%M')})\n" + _format(await _state())


# note: heat() has a parameter named wait, so it reaches the tool through this name
_wait_for = wait


@mcp.tool()
async def files(limit: int = 8) -> str:
    """Most recent G-code files on the printer."""
    r = await _req("GET", "/server/files/list", params={"root": "gcodes"})
    fl = sorted(r.json()["result"], key=lambda f: f.get("modified", 0), reverse=True)[:limit]
    return "\n".join(
        f"{time.strftime('%m-%d %H:%M', time.localtime(f['modified']))}  {f['path']}" for f in fl
    )


@mcp.tool()
async def upload(path: str, start: bool = False, alerts: bool = False) -> str:
    """Upload a local .gcode file to the printer; start=True also starts it (only when the user asked).
    alerts=True also turns on phone alerts for that print, as alerts('on') does."""
    p = _gcode_path(path)
    if isinstance(p, str):
        return p
    data = {"root": "gcodes", "print": "true" if start else "false"}
    with p.open("rb") as fh:
        r = await _req(
            "POST",
            "/server/files/upload",
            tries=1,
            timeout=600,
            files={"file": (p.name, fh, "application/octet-stream")},
            data=data,
        )
    res = r.json()
    started = bool(res.get("print_started", False))
    out = f"uploaded {res.get('item', {}).get('path', p.name)}; started={started}"
    if not alerts:
        return out
    # important: only for a print this call started; otherwise a watcher would wait for (and keep
    # the computer awake until) whatever print comes next
    if not started:
        why = "start=False" if not start else "the printer didn't start the print"
        return out + f"\nalerts not turned on: {why}; use alerts('on') once the print is running"
    return out + f"\n{await _alerts_on()}"


def _gcode_path(path: str) -> Path | str:
    p = Path(path).expanduser()
    if p.suffix != ".gcode" or not p.is_file():
        return f"refused: {p} is not an existing .gcode file"
    return p


@mcp.tool()
async def check_gcode(path: str, project: str = "") -> str:
    """Check a sliced .gcode file before printing it (read-only, local file).
    Reports time, filament per CFS slot with temperatures and the settings that change part size
    (flow ratio, fan, hole/contour/elephant-foot compensation, shrinkage), bed type, brim, supports,
    retraction, z-hop and wipe on loops, whether it starts with a tool change, and each part's base,
    height and brim. Warns about e.g. a tall narrow part without enough brim, and a filament whose
    settings differ from its calibration (see calibration) or that was never calibrated. With the
    printer reachable it also checks each tool against its CFS slot (up to 4 units, or none and the
    spool holder): a missing unit, an empty slot or another material is a warning, another colour or
    variant a note.
    project= the .3mf it was sliced from also lists settings made on single parts (which the G-code
    doesn't hold, e.g. a model's required hole compensation) and the presets the project stores."""
    p = _gcode_path(path)
    if isinstance(p, str):
        return p
    try:
        records, bad = calib.load_checked()
        note = ""
    except RuntimeError as e:
        records, bad, note = None, [], f"\n(calibration not checked: {e})"
    skipped = f"calibration entries skipped because they aren't readable: {', '.join(bad)}" if bad else ""
    loaded, live_pa = None, None
    try:
        q = await asyncio.wait_for(_query("box", "filament_rack", "extruder"), timeout=8)
        loaded = (q.get("box") or {}, q.get("filament_rack") or {})
        live_pa = (q.get("extruder") or {}).get("pressure_advance")
    except Exception as e:  # noqa: BLE001
        # important: the file check works offline; only the CFS comparison needs the printer
        note += f"\n(CFS not checked: the printer didn't answer: {e or 'no reply in 8 s'})"
    try:
        out = await asyncio.to_thread(check, p, records, skipped, loaded, live_pa)
    except Exception as e:  # noqa: BLE001
        # important: a bad calibration entry must never stop the slice check itself
        records, note = None, f"\n(calibration not checked: {e})"
        out = await asyncio.to_thread(check, p)
    if project:
        proj = Path(project).expanduser()
        if proj.suffix.lower() != ".3mf" or not proj.is_file():
            return out + f"\nproject not read: {proj} is not an existing .3mf file" + note
        try:
            out += "\n" + await asyncio.to_thread(projectfile.describe, proj, records)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            zipfile.BadZipFile,
            ElementTree.ParseError,
        ) as e:
            out += f"\nproject not read: {e}"
    return out + note


@mcp.tool()
async def measure_gcode(path: str, z: float | None = None, part: str = "") -> str:
    """Sizes a sliced .gcode file will print at one height (read-only, local file): each part's
    outside there and over its whole height, and its holes (round diameter, hex across flats, or
    width × length), as designed after the slicer's compensation. Use it to compare with caliper
    readings, to see what a test print's holes are, or to confirm a compensation change took.
    z in mm (default half the height); part filters by name."""
    p = _gcode_path(path)
    if isinstance(p, str):
        return p
    return await asyncio.to_thread(features, p, z, part)


@mcp.tool()
async def calibration_math(test: str, current: float = 0.0, result: float | None = None) -> str:
    """Work out a setting from an OrcaSlicer calibration print, and say what its labels mean.
    test=flow_pass1 | flow_pass2: current = the flow ratio the pass was sliced with, result = the
    best square's number (e.g. -5). test=tolerance: result = the smallest label the 6 mm hex key
    goes into (-1 if it fits none), current = the hole compensation it was sliced with."""
    if result is None:
        return "refused: give result (the best square's number, or the smallest hole label the key fits)"
    if test in ("flow_pass1", "flow_pass2"):
        if current <= 0:
            return "refused: give current, the flow ratio the pass was sliced with"
        return calmath.flow(current, result, test.removeprefix("flow_"))
    if test == "tolerance":
        return calmath.tolerance(result, current)
    return "refused: test must be flow_pass1, flow_pass2 or tolerance"


@mcp.tool()
async def calibration(
    action: str = "show",
    filament: str = "",
    gcode: str = "",
    flow_ratio: float | None = None,
    fan_max: float | None = None,
    hole_comp: float | None = None,
    contour_comp: float | None = None,
    elephant_foot: float | None = None,
    pressure_advance: float | None = None,
    nozzle: float | None = None,
    retraction: float | None = None,
    z_hop: float | None = None,
    z_hop_type: str = "",
    wipe_on_loops: bool | None = None,
    notes: str = "",
) -> str:
    """Calibrated settings per OrcaSlicer filament preset, kept on this computer; check_gcode warns
    when a slice doesn't match them. action: show | save | forget.
    save: filament is the preset name as OrcaSlicer shows it (e.g. "Fiberon PETG-rCF08 @K2").
    gcode= a slice made with the calibrated settings records all of them for that filament's slot
    (filament may be left out when the slice uses one filament); the named values (flow_ratio,
    fan_max %, hole_comp mm, retraction mm, z_hop mm, z_hop_type e.g. "Slope Lift", wipe_on_loops,
    ...) set or override single ones. Save only values the user confirmed."""
    try:
        records, bad = calib.load_checked()
    except RuntimeError as e:
        return str(e)
    skipped = f"\n(skipped unreadable entries: {', '.join(bad)})" if bad else ""
    if action == "show":
        if not records:
            return f"no calibrations recorded yet ({calib.RECORD})" + skipped
        return "\n".join(calib.describe(n, r) for n, r in sorted(records.items())) + skipped
    if action == "forget":
        if filament not in records:
            return f"nothing recorded for {filament!r}"
        records = calib.load()
        records.pop(filament, None)
        calib.save(records)
        return f"forgot {filament}"
    if action != "save":
        return "refused: action must be show, save or forget"
    values, parent = {}, ""
    if gcode:
        p = _gcode_path(gcode)
        if isinstance(p, str):
            return p
        cfg = await asyncio.to_thread(settings, p)
        names = presets(cfg)
        if "filament used [g]" not in cfg:
            return (
                "refused: that file doesn't say which filaments it uses (no 'filament used [g]');"
                " is it an OrcaSlicer slice?"
            )
        used = [i for i in used_slots(cfg) if i < len(names)]
        if not used:
            return "refused: that slice doesn't use any filament slot it names"
        if filament:
            # note: the same preset can sit in several slots; take the one the print uses
            slots = [i for i, n in enumerate(names) if n == filament]
            if not slots:
                return f"refused: {filament!r} isn't in that slice (it has {', '.join(names)})"
            slot = next((i for i in slots if i in used), slots[0])
        elif len(used) == 1:
            slot, filament = used[0], names[used[0]]
        else:
            several = ", ".join(names[i] for i in used)
            return f"refused: the slice uses several filaments ({several}); name one"
        values = calib.slot_values(cfg, slot)
        par = parents(cfg)
        parent = par[slot] if slot < len(par) else ""
    given = {
        "flow_ratio": flow_ratio,
        "fan_max": fan_max,
        "hole_comp": hole_comp,
        "contour_comp": contour_comp,
        "elephant_foot": elephant_foot,
        "pressure_advance": pressure_advance,
        "nozzle": nozzle,
        "retraction": retraction,
        "z_hop": z_hop,
        "wipe_on_loops": None if wipe_on_loops is None else int(wipe_on_loops),
    }
    values |= {k: float(v) for k, v in given.items() if v is not None}
    if z_hop_type:
        choices = calib.CHOICES["z_hop_type"]
        match = next((c for c in choices if c.lower() == z_hop_type.strip().lower()), None)
        if match is None:
            return f"refused: z_hop_type must be one of {', '.join(choices)}"
        values["z_hop_type"] = match
    if not filament:
        return "refused: name the filament preset to save"
    if not values:
        return "refused: nothing to save; give gcode= or values such as flow_ratio"
    # important: reload just before writing so a save made meanwhile isn't lost
    records = calib.load()
    rec = calib.update(records, filament, values, notes, parent)
    calib.save(records)
    return "saved " + calib.describe(filament, rec)


@mcp.tool()
async def history(limit: int = 5) -> str:
    """Recent print jobs: result, duration, filament."""
    r = await _req("GET", "/server/history/list", params={"limit": limit, "order": "desc"})
    out = []
    for j in r.json()["result"]["jobs"]:
        t = time.strftime("%m-%d %H:%M", time.localtime(j["start_time"]))
        out.append(
            f"{t} {j['status']:<10} print {_hms(j['print_duration'])} total {_hms(j['total_duration'])} "
            f"{j['filament_used'] / 1000:.1f} m  {j['filename']}"
        )
    return "\n".join(out) or "no jobs"


LOG_CHUNK, LOG_MAX_CHUNKS, MOONRAKER_LOG_BYTES = 4_000_000, 8, 1_000_000


async def _log_tail(name: str, nbytes: int) -> tuple[str, int]:
    """The last nbytes of a printer log and the file's size (0 when the printer didn't say)."""
    r = await _req("GET", f"/server/files/{name}", headers={"Range": f"bytes=-{nbytes}"}, timeout=60)
    total = r.headers.get("content-range", "").rpartition("/")[2]
    return r.text, int(total) if total.isdigit() else 0


async def _shutdown_story(klippy: str, size: int) -> str:
    """The latest shutdown in klippy.log, reading further back in chunks until one turns up."""
    text, start = klippy, max(size - LOG_CHUNK, 0)
    for _ in range(LOG_MAX_CHUNKS - 1):
        if logs.SHUTDOWN in text or start <= 0:
            break
        lo = max(start - LOG_CHUNK, 0)
        r = await _req(
            "GET", "/server/files/klippy.log", headers={"Range": f"bytes={lo}-{start - 1}"}, timeout=60
        )
        text, start = r.text + text, lo
    if logs.SHUTDOWN not in text:
        return f"last shutdown: none in the last {(size - start) / 1e6:.0f} MB of klippy.log"
    try:
        moonraker, _ = await _log_tail("moonraker.log", MOONRAKER_LOG_BYTES)
    except RuntimeError:
        moonraker = ""
    return logs.last_shutdown(text, moonraker) or "last shutdown: none found"


@mcp.tool()
async def diagnose(lines: int = 15, since_min: float = 0) -> str:
    """Recent errors/warnings from the console (with times) and klippy.log, known K2 codes explained,
    and the latest shutdown: when, Klipper's reason, errors and board shutdowns in the 30 s before
    it, the nozzle reading just before, whether the printer's own computer froze, and which apps
    connected just before (an emergency stop from a phone's web page shows up here); then the
    printer computer's free memory.
    since_min limits the console to the last N minutes, e.g. 10 for "errors in the last 10 minutes"."""
    out = []
    try:
        r = await _req("GET", "/server/gcode_store", params={"count": 1000})
        cutoff = time.time() - since_min * 60 if since_min > 0 else 0
        msgs = [
            f"{time.strftime('%H:%M:%S', time.localtime(m['time']))} {m['message'].strip()}"
            for m in r.json()["result"]["gcode_store"]
            if m.get("time", 0) >= cutoff
            and (m["message"].startswith("!!") or re.search(r"key\d{3}", m["message"]))
        ]
        span = f" in the last {since_min:g} min" if cutoff else ""
        out.append(f"console{span}:\n" + "\n".join(msgs[-lines:]) if msgs else f"console: no errors{span}")
    except RuntimeError as e:
        out.append(f"console: {e}")
    try:
        klippy, size = await _log_tail("klippy.log", LOG_CHUNK)
        bad = [
            line
            for line in klippy[-300_000:].splitlines()
            if re.search(r"error|exception|shutdown|timeout|key\d{3}", line, re.IGNORECASE)
            and not any(n in line for n in LOG_NOISE)
        ]
        out.append(
            "klippy.log (latest, not filtered by time):\n" + "\n".join(b[:200] for b in bad[-lines:])
            if bad
            else "klippy.log: nothing"
        )
        out.append(await _shutdown_story(klippy, size or len(klippy.encode())))
    except RuntimeError as e:
        out.append(f"klippy.log: {e}")
    if host := await _host():
        out.append(host)
    text = "\n".join(out)
    for code, why in KNOWN_CODES.items():
        if code in text:
            text += f"\n\n{code}: {why}"
    return text


NO_NTFY = (
    "phone alerts aren't set up: alerts('setup') makes the topics and shows QR codes to scan, or put "
    f"K2_NTFY=<your ntfy topic URL> in {config.ENV_FILE} (chmod 600)"
)


def _no_ntfy() -> str:
    return NO_NTFY + (f"\n{config.problem}" if config.problem else "")


STATE_DIR = Path(os.environ.get("K2_STATE_DIR", "~/.cache/k2-mcp")).expanduser()
ALERTS_PID, ALERTS_LOG = STATE_DIR / "alerts.pid", STATE_DIR / "alerts.log"
ALERT_END = "print (complete|error|cancelled|paused)|printer error|lost contact|klipper down|off target"


@mcp.tool()
async def notify(message: str, title: str = "K2", priority: int = 3, photo: bool = False) -> str:
    """Send a phone notification through ntfy (K2_NTFY), e.g. a test or a heads-up for the user.
    priority 1-5 (5 = urgent, rings through Do Not Disturb); photo attaches a camera frame."""
    if not 1 <= priority <= 5:
        return "refused: priority must be 1-5"
    n = Ntfy.from_env(None)
    if not n:
        return _no_ntfy()
    err = await n.send(title, message, priority, "printer", photo)
    return f"not sent: {err}" if err else f"sent (priority {priority}{', with photo' if photo else ''})"


def _alerts_pid() -> int | None:
    """PID of the running alert watcher, or None (also when the PID file is stale)."""
    try:
        pid = int(ALERTS_PID.read_text())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return None
    cmdline = Path(f"/proc/{pid}/cmdline")
    # important: PIDs get reused; on Linux make sure it is still our watcher before trusting it
    if cmdline.exists() and b"k2_mcp.watch" not in cmdline.read_bytes():
        return None
    return pid


def _alerts_tail(n: int = 5) -> str:
    try:
        lines = ALERTS_LOG.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-n:])


def _awake_prefix() -> list[str]:
    """Commands that keep this computer from sleeping while they run (Linux only for now)."""
    if not shutil.which("systemd-inhibit"):
        return []
    cmd = ["systemd-inhibit", "--what=sleep:idle", "--who=k2-mcp", "--why=K2 print alerts", "--mode=block"]
    # note: GNOME's own auto-suspend also needs a session inhibitor, which needs the session bus
    if shutil.which("gnome-session-inhibit") and os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        cmd += ["gnome-session-inhibit", "--inhibit", "suspend:idle", "--reason", "K2 print alerts"]
    return cmd


@mcp.tool()
async def alerts(action: str = "status", keep_awake: bool = True, new_topic: bool = False) -> str:
    """Phone alerts for the current or next print: setup | on | off | status.
    setup makes a random ntfy topic the first time and reuses it after (new_topic=True replaces
    it), saves it in the private settings file and opens its QR code on this computer's screen for
    the user to scan with the ntfy Android app; run it again to show the same code. The topic is a
    secret: it never appears in the reply. Use it when alerts aren't set up yet.
    on starts a background watcher that pushes errors, pauses and completion to ntfy (K2_NTFY)
    and stops by itself when the print ends; it outlives this session. Its alerts carry Status and
    Snapshot buttons that the phone can tap for an update (read-only). keep_awake also stops this
    computer sleeping until then (Linux). The watcher only notifies the phone: to hear about the
    print yourself, follow the log it reports (or call wait)."""
    if action == "setup":
        from k2_mcp import ntfysetup

        try:
            urls, report = await asyncio.to_thread(ntfysetup.setup, config.ENV_FILE, None, new_topic)
        except Exception as e:  # noqa: BLE001 - say why setup failed, without a traceback
            return f"setup failed: {type(e).__name__}: {e}"
        # important: this server sends alerts and starts watchers with the topic at once
        os.environ.update(urls)
        for key in ntfysetup.OLD_KEYS:
            os.environ.pop(key, None)
        restart = (
            "\nrestart running alerts (off, then on) to use a new topic"
            if new_topic and _alerts_pid()
            else ""
        )
        return report + restart
    pid = _alerts_pid()
    if action == "status":
        state = f"alerts on (pid {pid})" if pid else "alerts off"
        tail = _alerts_tail()
        return state + (f"\nlast events:\n{tail}" if tail else "")
    if action == "off":
        if not pid:
            return "alerts were already off"
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGTERM)
        ALERTS_PID.unlink(missing_ok=True)
        return "alerts off"
    if action != "on":
        return "refused: action must be setup, on, off or status"
    return await _alerts_on(keep_awake)


async def _alerts_on(keep_awake: bool = True) -> str:
    """Start the background alert watcher, unless one is already running."""
    pid = _alerts_pid()
    if pid:
        return f"alerts already on (pid {pid}); events are logged to {ALERTS_LOG}\n{_alerts_tail()}"
    if not os.environ.get("K2_NTFY", "").strip():
        return _no_ntfy()
    # note: private, since a failed alert's log line could name the ntfy server
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        STATE_DIR.chmod(0o700)
    watch = [sys.executable, "-m", "k2_mcp.watch", "--until", "done", "--wait-start"]
    cmd = (_awake_prefix() if keep_awake else []) + watch
    fd = os.open(ALERTS_LOG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as log:
        # important: a plain Popen in its own session, not asyncio's subprocess: asyncio kills
        # its children when the event loop closes, and alerts must outlive this MCP server.
        proc = await asyncio.to_thread(
            subprocess.Popen,
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    ALERTS_PID.write_text(str(proc.pid))
    await asyncio.sleep(3)
    if proc.poll() is not None:
        ALERTS_PID.unlink(missing_ok=True)
        return f"alerts failed to start (exit {proc.returncode}):\n{_alerts_tail()}"
    awake = " and keeping this computer awake" if keep_awake and cmd[0] != sys.executable else ""
    # important: an MCP server can't wake the agent, so tell it how to follow the print itself
    log = shlex.quote(str(ALERTS_LOG))
    return (
        f"alerts on (pid {proc.pid}){awake} until the print ends\n{_alerts_tail()}\n"
        f"These go to the phone only. To be told yourself, run in the background: "
        f"until grep -qE {shlex.quote(ALERT_END)} {log}; do sleep 60; done; tail -4 {log}"
    )


DRY_BACKUP_S = 15 * 60  # note: the backup timer fires this long after the dry should have ended


@mcp.tool()
async def dry(
    action: str = "status",
    material: str = "",
    temp: float | None = None,
    hours: float | None = None,
    spool_on_bed: bool = False,
    keep_awake: bool = True,
) -> str:
    """Dry a filament spool on the heated bed: start | off | status.
    start heats the bed and keeps moving its target so the chamber air holds the material's drying
    temperature (e.g. PETG-CF 65°C for 8 h; temp=/hours= override), sets the chamber fan to vent
    just above it, and watches in the background, outliving this session: phone alerts (ntfy) when
    the chamber overheats, the bed doesn't hold, the printer starts moving, Klipper stops or the
    printer goes offline, a reminder to flip the spool halfway, and a message when done. At the end,
    on off or if it fails, the bed goes off and the fan returns to its own target; a backup timer
    (Linux) does the same if the process dies. keep_awake stops this computer sleeping meanwhile.
    Only start once the user confirms the spool lies flat on the bed and the printer is closed
    (spool_on_bed=True), and warn them: nothing may home Z or start a print until the spool is off
    the bed, since homing raises the bed to the nozzle."""
    if action == "status":
        st = drying.running()
        tail = _tail(DRY_LOG)
        return (drying.summary(st) if st else "no dry running") + (f"\nlast lines:\n{tail}" if tail else "")
    if action == "off":
        return await drying.off()
    if action != "start":
        return "refused: action must be start, off or status"
    got = drying.plan(material, temp, hours)
    if isinstance(got, str):
        return got
    if not spool_on_bed:
        return (
            "refused: ask the user to lay the spool flat on the bed and close the printer, then call "
            "again with spool_on_bed=True; tell them nothing may home Z or start a print meanwhile"
        )
    if drying.running():
        return "refused: a dry is already running (dry('off') ends it)"
    async with _lock:
        q = await _query("webhooks", "print_stats", "idle_timeout")
        if (q.get("webhooks") or {}).get("state") != "ready":
            return "refused: Klipper isn't ready (status says why)"
        if q["print_stats"]["state"] in ("printing", "paused"):
            return "refused: a print is active"
        if _busy({"ps": q["print_stats"], "s": q}):
            return BUSY
    t, h = got
    return await _dry_start(material, t, h, keep_awake)


DRY_LOG = STATE_DIR / "dry.log"


def _tail(path: Path, n: int = 5) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def _dry_backup(hours: float) -> str:
    """A systemd timer that tidies up after a dry whose process died; a note on what was set up."""
    if not shutil.which("systemd-run"):
        return "no backup timer (needs systemd)"
    env = [
        f"--setenv={k}={os.environ[k]}"
        for k in ("K2_HOST", "K2_STATE_DIR", "K2_CONFIG_DIR")
        if os.environ.get(k)
    ]
    secs = int(hours * 3600 + DRY_BACKUP_S)
    cmd = [
        "systemd-run",
        "--user",
        "--quiet",
        f"--on-active={secs}",
        f"--unit=k2-dry-backup-{int(time.time())}",
        *env,
        sys.executable,
        "-m",
        "k2_mcp.dry",
        "off",
        "--stale",
    ]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError) as e:
        return f"no backup timer ({type(e).__name__})"
    return (
        "a backup timer turns the bed off if the dry's process dies"
        if done.returncode == 0
        else ("no backup timer (systemd-run failed)")
    )


async def _dry_start(material: str, temp: float, hours: float, keep_awake: bool) -> str:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    run = [sys.executable, "-m", "k2_mcp.dry", "run", "--temp", f"{temp:g}", "--hours", f"{hours:g}"]
    if material:
        run += ["--material", material]
    prefix = (
        [a.replace("K2 print alerts", "K2 filament drying") for a in _awake_prefix()] if keep_awake else []
    )
    fd = os.open(DRY_LOG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as log:
        # important: its own session, like the alert watcher, so the dry outlives this server
        proc = await asyncio.to_thread(
            subprocess.Popen,
            prefix + run,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    await asyncio.sleep(5)
    if proc.poll() is not None:
        return f"dry failed to start (exit {proc.returncode}):\n{_tail(DRY_LOG)}"
    backup = await asyncio.to_thread(_dry_backup, hours)
    alerts = (
        "phone alerts on" if os.environ.get("K2_NTFY", "").strip() else "no phone alerts (K2_NTFY isn't set)"
    )
    awake = ", keeping this computer awake" if prefix else ""
    log_q = shlex.quote(str(DRY_LOG))
    return (
        f"drying at {temp:g}°C for {hours:g} h ({alerts}{awake}; {backup})\n{_tail(DRY_LOG)}\n"
        "Tell the user: nothing may home Z or start a print until the spool is off the bed. "
        "To be told yourself, run in the background: "
        f"until grep -qE {shlex.quote(drying.ALERT_END)} {log_q}; do sleep 60; done; tail -4 {log_q}"
    )


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
