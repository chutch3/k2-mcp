"""Read the filament and travel settings a slice used, from the settings OrcaSlicer writes into the G-code."""

import csv
import math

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


def names(v: str) -> list[str]:
    """A quoted, ';'-separated OrcaSlicer list such as filament_settings_id or inherits_group.

    Preset names may hold commas or semicolons inside their quotes: '"A, 1";"B"' -> ['A, 1', 'B'].
    """
    if not v:
        return []
    return [f.strip() for f in next(csv.reader([v], delimiter=";", quotechar='"', skipinitialspace=True))]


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
    """The settings a slice used for one filament slot (0-based)."""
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
