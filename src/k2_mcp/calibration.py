"""Calibrated settings per filament, kept on this computer, so a slice can be checked against them.

The record is a small JSON file (K2_CONFIG_DIR, default ~/.config/k2-mcp/calibration.json) keyed by
the OrcaSlicer filament preset name, e.g. "Fiberon PETG-rCF08 @K2". Values are the slicer settings
a calibration settled, stored under the same names OrcaSlicer writes into the G-code.
"""

import csv
import json
import math
import os
import tempfile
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
    "retraction": ("retraction_length", False, "retraction {} mm"),
    "z_hop": ("z_hop", False, "z-hop {} mm"),
    "z_hop_type": ("z_hop_types", False, "z-hop type {}"),
    "wipe_on_loops": ("wipe_on_loops", False, "wipe on loops {}"),
}
# note: printer settings a filament preset can override; its value is "nil" when it doesn't
FILAMENT_OVERRIDES = {
    "retraction": "filament_retraction_length",
    "z_hop": "filament_z_hop",
    "z_hop_type": "filament_z_hop_types",
}
# note: settings kept as text rather than numbers, with the values OrcaSlicer allows
CHOICES = {"z_hop_type": ("Auto Lift", "Normal Lift", "Slope Lift", "Spiral Lift")}
SWITCHES = {"wipe_on_loops"}
# note: what calibration() can save, which is also the order show() prints them in
NAMES = tuple(SETTINGS)


class RecordError(RuntimeError):
    """The calibration record file can't be used as it is."""


def names(v: str) -> list[str]:
    """A quoted, ';'-separated OrcaSlicer list such as filament_settings_id or inherits_group.

    Preset names may hold commas or semicolons inside their quotes: '"A, 1";"B"' -> ['A, 1', 'B'].
    """
    if not v:
        return []
    return [f.strip() for f in next(csv.reader([v], delimiter=";", quotechar='"', skipinitialspace=True))]


def _clean(rec: object) -> dict | None:
    """A record with only usable values, or None when it isn't a record at all."""
    if not isinstance(rec, dict):
        return None
    vals = rec.get("values", {})
    vals = {k: value(k, v) for k, v in vals.items()} if isinstance(vals, dict) else {}
    out = {k: v for k, v in rec.items() if k != "values" and isinstance(v, str)}
    return {**out, "values": {k: v for k, v in vals.items() if v is not None}}


def load(path: Path = RECORD) -> dict[str, dict]:
    """The records; entries that aren't records (e.g. after a hand edit) are left out."""
    return load_checked(path)[0]


def load_checked(path: Path = RECORD) -> tuple[dict[str, dict], list[str]]:
    """The records plus the names of entries that were skipped because they aren't usable."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}, []
    except (OSError, ValueError) as e:
        raise RecordError(f"can't read the calibration record {path}: {e}") from e
    if not isinstance(data, dict):
        # important: refuse rather than return {}, or the next save would overwrite the file
        raise RecordError(f"the calibration record {path} isn't a JSON object; fix or remove it")
    good, bad = {}, []
    for name, rec in data.items():
        clean = _clean(rec)
        if clean is None:
            bad.append(str(name))
        else:
            good[str(name)] = clean
    return good, bad


def save(records: dict[str, dict], path: Path = RECORD) -> None:
    """Write the records in one step: a unique temp file in the same folder, then a rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(records, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def number(v: object) -> float | None:
    """A setting's value as a number: '100%' -> 100, '0.812' -> 0.812; None if it isn't one."""
    try:
        f = float(str(v).strip().rstrip("%"))
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def value(name: str, v: object) -> float | str | None:
    """One stored or sliced value in its kind: a number, or for a choice setting one of its choices."""
    if name in CHOICES:
        text = str(v).strip()
        return text if text in CHOICES[name] else None
    return number(v)


def _pick(raw: str, slot: int, per_slot: bool) -> str:
    parts = [p.strip() for p in raw.split(",")]
    return parts[slot] if per_slot and slot < len(parts) else parts[0]


def slot_values(cfg: dict[str, str], slot: int) -> dict[str, float | str]:
    """The calibrated settings as a slice used them for one filament slot (0-based)."""
    out = {}
    for name, (key, per_slot, _) in SETTINGS.items():
        raw = cfg.get(key)
        over = cfg.get(FILAMENT_OVERRIDES.get(name, ""))
        # important: a filament preset's own retraction or z-hop wins over the printer's
        if over is not None and _pick(over, slot, True) not in ("", "nil"):
            raw = _pick(over, slot, True)
        if raw is None:
            continue
        v = value(name, _pick(raw, slot, per_slot))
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


def same(a: float | str, b: float | str) -> bool:
    if isinstance(a, str) or isinstance(b, str):
        return a == b
    return abs(a - b) <= 1e-6 + 1e-6 * abs(b)


def fmt(v: float | str) -> str:
    return v if isinstance(v, str) else f"{v:g}"


def bare(name: str, v: float | str) -> str:
    """A value alone, as people read it: 0.4, Slope Lift, on."""
    return ("on" if v else "off") if name in SWITCHES else fmt(v)


def show(name: str, v: float | str) -> str:
    """One setting for people: show('fan_max', 50) -> 'max fan 50%'."""
    text = bare(name, v)
    return SETTINGS[name][2].format(text) if name in SETTINGS else f"{name} {text}"


def find(records: dict[str, dict], preset: str, parent: str) -> tuple[str, dict] | None:
    """The record for a slot's filament preset, or a sibling's: one sharing its parent preset.

    A reopened project can carry its own copy of the system preset (e.g. "X @System") where the
    calibration lives in a user preset made from it ("X @K2"); the sibling match catches that.
    Only an unambiguous sibling counts: exactly one record, and not through a Generic preset.
    """
    if preset in records:
        return preset, records[preset]
    family = {f for f in (preset, parent) if f and not f.lower().startswith("generic")}
    hits = [(n, r) for n, r in records.items() if family & {n, r.get("parent", "")}]
    return hits[0] if len(hits) == 1 else None


def compare(records: dict[str, dict], preset: str, parent: str, used: dict[str, float | str]) -> list[str]:
    """Warnings for one slot: no calibration, another preset than the calibrated one, or values off."""
    hit = find(records, preset, parent)
    if hit is None:
        return [f"{preset or 'this filament'} has no calibration recorded (calibration('show') lists them)"]
    name, rec = hit
    want = rec.get("values", {})
    diffs = [
        f"{show(k, used[k])} (calibrated {bare(k, v)})"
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
