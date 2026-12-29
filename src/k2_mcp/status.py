"""k2-mcp status: the printer's progress in one line, for status bars and prompts.

  k2-mcp status           # K2 ▕████████▋     ▏43% · L44/158 · 23m left · 245/70°C
  k2-mcp status --json    # the same facts as JSON, for scripts
  k2-mcp status --width 20
  k2-mcp status --fresh   # ask the printer for its layer count and time left now (about 2 s)
  k2-mcp status --plain   # A:PLA B:PETG ... instead of coloured blocks, for terminals without colour

After the progress it shows each CFS slot as a block in its filament's colour with the material
written on it (dimmed and marked - when empty), one group of four per CFS unit, or the spool
holder when there is no CFS. During a print, ▸
marks the slot the file feeds from; the printer doesn't report which slot is loaded otherwise, so
outside a print nothing is marked.

The printer's own layer count and time left take about 2 s to read, so they are kept for a
minute (in $K2_STATE_DIR, default ~/.cache/k2-mcp); in between, the layer follows the nozzle
height and the time left counts down. Most calls answer in well under a second.

It never fails: when the printer can't be reached it prints "K2 offline" and exits 0, so a
status bar that runs it every few seconds just shows that.
"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote

from k2_mcp import cfs, dry, logs

BLOCKS = " ▏▎▍▌▋▊▉█"
OFFLINE = {"state": "offline"}
KLIPPER_REASON_CHARS = 40
CR_KEEP_S = 60


def bar(frac: float, width: int = 14) -> str:
    """A progress bar of width cells, with eighth-cell steps: bar(0.5, 4) -> '██  '."""
    frac = min(max(frac, 0.0), 1.0)
    eighths = round(frac * width * 8)
    full, part = divmod(eighths, 8)
    return ("█" * full + (BLOCKS[part] if part else "")).ljust(width)


def short(seconds: float) -> str:
    """A duration as people read it in a status bar: 95 -> '2m', 4000 -> '1h07m'."""
    m = max(round(seconds / 60), 0)
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


# note: label width by how many slots share the line, so 16 slots still fit a status bar
LABEL_WIDTHS = ((5, 7), (8, 4))


def _width(count: int) -> int:
    """Label width for a line of `count` slots: 7 for one CFS, 4 for two, 0 (colour only) above."""
    return next((w for n, w in LABEL_WIDTHS if count <= n), 0)


def _label(x: dict, width: int = 7) -> str:
    """What a slot's block says: its material cut to width, or 'spool' for the holder."""
    if not x["unit"]:
        return (x["material"] or "spool")[: max(width, 5)]
    m = x["material"] or "?"
    return ("?" if m == "unknown material" else m)[:width]


def swatches(f: dict, plain: bool = False) -> str:
    """The slots from facts() as blocks in each filament's colour with its material written on them,
    ▸ before the one in use. Plain: 'A:PLA ▸B:PETG C:- D:PLA'."""
    groups: dict[int, list[str]] = {}
    found = f.get("cfs") or []
    width = _width(len(found))
    for x in found:
        active = x["slot"] == f.get("active")
        mark = "▸" if active else ""
        # note: the slot in use keeps its full name even when the others shrink to colour
        w = 7 if active else width
        name = x["slot"][2] if x["unit"] else "spool"
        if plain:
            if not x["unit"]:
                cell = f"spool:{x['material'] or 'set'}" if x["colour"] else "spool:-"
            else:
                if not w:
                    cell = name if x["colour"] else "-"
                else:
                    cell = f"{name}:{_label(x, w)}" if x["colour"] else f"{name}:-"
        elif x["colour"]:
            r, g, b = (int(x["colour"][i : i + 2], 16) for i in (1, 3, 5))
            # note: dark text on light filament, light text on dark, by perceived brightness
            fg = "0;0;0" if 0.299 * r + 0.587 * g + 0.114 * b > 140 else "255;255;255"
            text = _label(x, w) if w else ""
            cell = (
                f"\x1b[48;2;{r};{g};{b}m\x1b[38;2;{fg}m {text} \x1b[0m"
                if text
                else f"\x1b[48;2;{r};{g};{b}m  \x1b[0m"
            )
        else:
            cell = f"\x1b[2m {name} - \x1b[0m" if w else "\x1b[2m··\x1b[0m"
        groups.setdefault(x["unit"], []).append(mark + cell)
    # note: CFS units first, the spool holder (unit 0) last
    order = sorted(groups, key=lambda u: u or 9)
    sep = "" if plain and not width else " "
    return "  ".join(sep.join(groups[u]) for u in order)


def facts(st: dict, cr_age: float = 0) -> dict:
    """What a status bar shows, from server._state(): state, file, progress, layer, time left, temps.

    cr_age: how old st["cr"] (the printer's layer count and time left) is, in seconds.
    """
    s, ps, meta, cr = st["s"], st["ps"], st["meta"], st.get("cr") or {}
    ex, bed = s["extruder"], s["heater_bed"]
    out: dict = {
        "state": ps.get("state", "?"),
        "nozzle": round(ex["temperature"]),
        "bed": round(bed["temperature"]),
    }
    if ps.get("message"):
        out["message"] = ps["message"]
    wh = s.get("webhooks") or {}
    if wh.get("state") not in (None, "ready"):
        out["klipper"] = wh["state"]
        out["klipper_reason"] = logs.klipper_reason(wh.get("state_message", ""))
    if (dried := dry.running()) and ps.get("state") not in ("printing", "paused"):
        out["drying"] = dry.summary(dried)
    found = cfs.slots(s.get("box"), s.get("filament_rack"))
    if found:
        out["cfs"] = [{k: x[k] for k in ("slot", "unit", "colour", "material")} for x in found]
    if st.get("tool") is not None and ps.get("state") in ("printing", "paused"):
        out["active"] = cfs.tool_slot(st["tool"], s.get("box"))
    if ps.get("filename"):
        out["file"] = ps["filename"]
        prog = s["virtual_sdcard"].get("progress", 0) or 0
        out["progress"] = round(prog, 3)
        if out["state"] in ("printing", "paused"):
            z = s.get("toolhead", {}).get("position", [0, 0, 0])[2]
            flh, height, total = (
                meta.get("first_layer_height"),
                meta.get("object_height"),
                cr.get("TotalLayer"),
            )
            lh = meta.get("layer_height")
            if not lh and total and total > 1 and height and flh:
                # note: Moonraker can't read a Creality_Print header; the layer count gives the height
                lh = (height - flh) / (total - 1)
            if total and cr.get("layer") == 0:
                # note: the start routine (heating, purging, probing) moves Z well above the
                # first layer, so the height would claim layers that haven't printed yet
                out["layer"], out["layers"] = 0, total
            elif lh and flh and z >= flh:
                out["layer"] = round((z - flh) / lh) + 1
                out["layers"] = total or (round((height - flh) / lh) + 1 if height else None)
                if out["layers"]:
                    out["layer"] = min(out["layer"], out["layers"])
                else:
                    del out["layers"]
            elif total:
                out["layer"], out["layers"] = cr.get("layer"), total
            left = cr.get("printLeftTime")
            left = max(left - cr_age, 0) if left else None
            est = meta.get("estimated_time")
            if left is None and est and prog > 0.01:
                left = max(est * (1 - prog), 0)
            if left is not None:
                out["left_s"] = round(left)
    return out


def line(f: dict, width: int = 14, plain: bool = False) -> str:
    """One status-bar line from facts()."""
    if f["state"] == "offline":
        return "K2 offline"
    text, sw = _line(f, width), swatches(f, plain)
    return f"{text} · {sw}" if sw else text


def _line(f: dict, width: int) -> str:
    state = f["state"]
    temps = f"{f['nozzle']}/{f['bed']}°C"
    if f.get("drying"):
        return f"K2 {f['drying']}"
    if f.get("klipper"):
        # note: the print state is stale then, so show only what's wrong
        why = f.get("klipper_reason") or ""
        return f"K2 klipper {f['klipper']}" + (f": {why[:KLIPPER_REASON_CHARS]}" if why else "")
    if state in ("printing", "paused"):
        prog = f.get("progress", 0)
        parts = [f"K2{' ⏸' if state == 'paused' else ''} ▕{bar(prog, width)}▏{prog * 100:.0f}%"]
        if f.get("layers"):
            parts.append(f"L{f.get('layer')}/{f['layers']}")
        if f.get("left_s") is not None:
            parts.append(f"{short(f['left_s'])} left")
        parts.append(temps)
        return " · ".join(parts)
    if state == "complete":
        return f"K2 done ✓ {f.get('file', '')}".rstrip()
    if state == "error":
        return f"K2 error: {f.get('message', '?')}"
    return f"K2 {state} · {temps}"


def _kept(path: Path, filename: str) -> tuple[dict, float] | None:
    """The printer's status kept by an earlier call for this file, and its age, if under a minute."""
    try:
        kept = json.loads(path.read_text())
        age = time.time() - kept["t"]
        if kept["file"] == filename and 0 <= age < CR_KEEP_S and isinstance(kept["cr"], dict):
            return kept["cr"], age
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _keep(path: Path, filename: str, cr: dict) -> None:
    keep = {k: cr[k] for k in ("TotalLayer", "layer", "printLeftTime") if k in cr}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"t": time.time(), "file": filename, "cr": keep}))
        tmp.replace(path)
    except OSError:
        pass


TOOL_SCAN_BYTES = 256 * 1024


async def _tool(path: Path, name: str, meta: dict) -> int | None:
    """The first tool the printing file selects, read once from the printer and kept per file."""
    try:
        kept = json.loads(path.read_text())
        if kept.get("file") == name:
            return kept.get("tool")
    except (OSError, ValueError, AttributeError):
        pass
    from k2_mcp import server

    end = int(meta.get("gcode_start_byte") or 0) + TOOL_SCAN_BYTES
    r = await server._req(
        "GET", f"/server/files/gcodes/{quote(name)}", tries=1, timeout=5, headers={"Range": f"bytes=0-{end}"}
    )
    # note: a server that ignores Range sends the whole file; only the start is needed
    tool = cfs.first_tool(r.content[: end + 1].decode(errors="replace"))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"file": name, "tool": tool}))
    except OSError:
        pass
    return tool


async def _facts(fresh: bool = False) -> dict:
    # note: imported here so `k2-mcp status --help` works without the printer settings
    from k2_mcp import server

    if not server.HOST:
        return OFFLINE
    path = server.STATE_DIR / "status-printer.json"
    try:
        st = await asyncio.wait_for(server._state(None), timeout=5)
        name, age = st["ps"].get("filename", ""), 0.0
        if st["ps"].get("state") in ("printing", "paused") and name:
            kept = None if fresh else _kept(path, name)
            if kept:
                st["cr"], age = kept
            else:
                st["cr"] = await asyncio.wait_for(server._cr(0), timeout=5)
                if st["cr"]:
                    _keep(path, name, st["cr"])
            try:
                kept_tool = _tool(server.STATE_DIR / "status-tool.json", name, st["meta"])
                st["tool"] = await asyncio.wait_for(kept_tool, timeout=5)
            except Exception:  # noqa: BLE001
                # note: the slot marker is optional; the rest of the line still shows
                st["tool"] = None
        return facts(st, age)
    except Exception:  # noqa: BLE001
        # important: a status bar must never show a traceback; unreachable is just "offline"
        return OFFLINE


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="k2-mcp status", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--json", action="store_true", help="print the facts as JSON instead of a line")
    p.add_argument("--width", type=int, default=14, help="progress bar width in characters (default 14)")
    p.add_argument(
        "--fresh", action="store_true", help="ask the printer for its layer count and time left now"
    )
    p.add_argument("--plain", action="store_true", help="slot letters instead of coloured blocks")
    args = p.parse_args(argv)
    f = asyncio.run(_facts(args.fresh))
    sys.stdout.write((json.dumps(f) if args.json else line(f, max(args.width, 1), args.plain)) + "\n")
