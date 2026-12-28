"""k2-mcp status: the printer's progress in one line, for status bars and prompts.

  k2-mcp status           # K2 ▕████████▋     ▏43% · L44/158 · 23m left · 245/70°C
  k2-mcp status --json    # the same facts as JSON, for scripts
  k2-mcp status --width 20
  k2-mcp status --fresh   # ask the printer for its layer count and time left now (about 2 s)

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

BLOCKS = " ▏▎▍▌▋▊▉█"
OFFLINE = {"state": "offline"}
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
            if lh and flh and z >= flh:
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


def line(f: dict, width: int = 14) -> str:
    """One status-bar line from facts()."""
    state = f["state"]
    if state == "offline":
        return "K2 offline"
    temps = f"{f['nozzle']}/{f['bed']}°C"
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
    args = p.parse_args(argv)
    f = asyncio.run(_facts(args.fresh))
    sys.stdout.write((json.dumps(f) if args.json else line(f, max(args.width, 1))) + "\n")
