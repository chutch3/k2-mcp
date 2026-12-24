"""Calibrated settings per filament, kept on this computer, so a slice can be checked against them.

The record is a small JSON file (K2_CONFIG_DIR, default ~/.config/k2-mcp/calibration.json) keyed by
the OrcaSlicer filament preset name, e.g. "Fiberon PETG-rCF08 @K2". Values are the slicer settings
a calibration settled, stored under the same names OrcaSlicer writes into the G-code.
"""

import json
import os
import time
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("K2_CONFIG_DIR", "~/.config/k2-mcp")).expanduser()
RECORD = CONFIG_DIR / "calibration.json"

# note: friendly name -> (G-code setting key, one value per filament slot?, how to show a value)
SETTINGS = {
    "flow_ratio": ("filament_flow_ratio", True, "flow ratio {}"),
    "pressure_advance": ("pressure_advance", True, "pressure advance {}"),
    "fan_max": ("fan_max_speed", True, "max fan {}%"),
    "nozzle": ("nozzle_temperature", True, "nozzle {}°C"),
    "shrink": ("filament_shrink", True, "shrinkage {}%"),
    "hole_comp": ("xy_hole_compensation", False, "hole compensation {} mm"),
    "contour_comp": ("xy_contour_compensation", False, "contour compensation {} mm"),
    "elephant_foot": ("elefant_foot_compensation", False, "elephant foot compensation {} mm"),
}
# note: what calibration() can save, which is also the order show() prints them in
NAMES = tuple(SETTINGS)


def load(path: Path = RECORD) -> dict[str, dict]:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise RuntimeError(f"can't read the calibration record {path}: {e}") from e
    return data if isinstance(data, dict) else {}


def save(records: dict[str, dict], path: Path = RECORD) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(records, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def number(v: object) -> float | None:
    """A setting's value as a number: '100%' -> 100, '0.812' -> 0.812; None if it isn't one."""
    try:
        return float(str(v).strip().rstrip("%"))
    except ValueError:
        return None


def slot_values(cfg: dict[str, str], slot: int) -> dict[str, float]:
    """The calibrated settings as a slice used them for one filament slot (0-based)."""
    out = {}
    for name, (key, per_slot, _) in SETTINGS.items():
        raw = cfg.get(key)
        if raw is None:
            continue
        parts = [p.strip() for p in raw.split(",")]
        v = number(parts[slot] if per_slot and slot < len(parts) else parts[0])
        if v is not None:
            out[name] = v
    # important: pressure advance is only used when enabled; a disabled value means nothing
    enabled = [p.strip() for p in cfg.get("enable_pressure_advance", "").split(",")]
    if "pressure_advance" in out and (enabled[slot] if slot < len(enabled) else "1") == "0":
        del out["pressure_advance"]
    return out


def stamp(values: dict, notes: str = "", parent: str = "") -> dict:
    rec = {"values": values, "updated": time.strftime("%Y-%m-%d")}
    if notes:
        rec["notes"] = notes
    if parent:
        rec["parent"] = parent
    return rec


def same(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-6 + 1e-6 * abs(b)


def fmt(v: float) -> str:
    return f"{v:g}"


def show(name: str, v: float) -> str:
    """One setting for people: show('fan_max', 50) -> 'max fan 50%'."""
    return SETTINGS[name][2].format(fmt(v)) if name in SETTINGS else f"{name} {fmt(v)}"


def find(records: dict[str, dict], preset: str, parent: str) -> tuple[str, dict] | None:
    """The record for a slot's filament preset, or a sibling's: one sharing its parent preset.

    A reopened project can carry its own copy of the system preset (e.g. "X @System") where the
    calibration lives in a user preset made from it ("X @K2"); the sibling match catches that.
    """
    if preset in records:
        return preset, records[preset]
    family = {preset, parent} - {""}
    for name, rec in records.items():
        if family & {name, rec.get("parent", "")}:
            return name, rec
    return None


def compare(records: dict[str, dict], preset: str, parent: str, used: dict[str, float]) -> list[str]:
    """Warnings for one slot: no calibration, another preset than the calibrated one, or values off."""
    hit = find(records, preset, parent)
    if hit is None:
        return [f"{preset or 'this filament'} has no calibration recorded (calibration('show') lists them)"]
    name, rec = hit
    want = rec.get("values", {})
    diffs = [
        f"{show(k, used[k])} (calibrated {fmt(v)})"
        for k, v in want.items()
        if k in used and not same(used[k], v)
    ]
    out = []
    if name != preset:
        out.append(f"uses {preset or '?'}, not your calibrated preset {name}")
    if diffs:
        out.append(("differs from calibration: " if name == preset else "") + ", ".join(diffs))
    return out


def update(records: dict[str, dict], filament: str, values: dict, notes: str = "", parent: str = "") -> dict:
    """Merge new values into a filament's record (creating it) and return the record."""
    old = records.get(filament, {})
    merged = {**old.get("values", {}), **values}
    rec = stamp(merged, notes or old.get("notes", ""), parent or old.get("parent", ""))
    records[filament] = rec
    return rec


def describe(name: str, rec: dict) -> str:
    vals = rec.get("values", {})
    shown = ", ".join(show(k, vals[k]) for k in NAMES if k in vals)
    extra = [rec.get("updated", "")] + ([f"made from {rec['parent']}"] if rec.get("parent") else [])
    line = f"{name} ({', '.join(e for e in extra if e)}): {shown or 'no values'}"
    return line + (f" — {rec['notes']}" if rec.get("notes") else "")
