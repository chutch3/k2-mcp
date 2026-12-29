"""Read-only summary of an OrcaSlicer G-code file, to check a slice before printing it.

One pass over the file: the settings OrcaSlicer writes as `; key = value` comments, the tool
changes, and per object (EXCLUDE_OBJECT blocks) its first-layer footprint, height and brim.
"""

import math
import re
from pathlib import Path

from k2_mcp import calibration, cfs

SETTING = re.compile(r"^; ([\w \[\]()]+?) = (.*)$")
AXIS = re.compile(r"([XYZE])(-?[\d.]+)")
OBJECT_NAME = re.compile(r"NAME=(\S+)")

# note: which per-filament key holds the bed temperature for each plate type
BED_KEYS = {
    "Cool Plate": "cool_plate_temp",
    "Engineering Plate": "eng_plate_temp",
    "High Temp Plate": "hot_plate_temp",
    "Textured PEI Plate": "textured_plate_temp",
    "Textured Cool Plate": "textured_cool_plate_temp",
    "Supertack Plate": "supertack_plate_temp",
}
TALL_RATIO, MIN_BRIM_MM = 5, 3


class _Obj:
    def __init__(self) -> None:
        self.base: list[float] = [math.inf, math.inf, -math.inf, -math.inf]
        self.top = 0.0

    def grow(self, x: float, y: float) -> None:
        b = self.base
        b[0], b[1], b[2], b[3] = min(b[0], x), min(b[1], y), max(b[2], x), max(b[3], y)

    @property
    def size(self) -> tuple[float, float]:
        return self.base[2] - self.base[0], self.base[3] - self.base[1]


def _slots(v: str) -> list[str]:
    return [s.strip().strip('"') for s in re.split(r"[;,]", v)] if v else []


def slot_name(tool: int) -> str:
    """T0-T3 are CFS 1 slots A-D, T4-T7 CFS 2, and so on."""
    unit = f"CFS{tool // 4 + 1} " if tool >= 4 else ""
    return f"{unit}{'ABCD'[tool % 4]}"


def _gap(o: _Obj, x: float, y: float) -> float:
    """Distance from a point to the part's first-layer outline box (0 inside it)."""
    dx = max(o.base[0] - x, 0, x - o.base[2])
    dy = max(o.base[1] - y, 0, y - o.base[3])
    return math.hypot(dx, dy)


def _brims(objs: dict[str, _Obj], sections: list[tuple[str, list[tuple[float, float]]]]) -> dict[str, float]:
    """Brim width per part: how far its brim's outermost line reaches from the part."""
    reach: dict[str, float] = {}
    for name, pts in sections:
        o = objs.get(name)
        if o and pts and o.base[0] != math.inf:
            reach[name] = max(reach.get(name, 0.0), max(_gap(o, x, y) for x, y in pts))
    return reach


def settings(path: Path) -> dict[str, str]:
    """Only the `; key = value` settings of a G-code file (first occurrence of each)."""
    cfg: dict[str, str] = {}
    with path.open(errors="replace") as fh:
        for line in fh:
            if line.startswith("; ") and (m := SETTING.match(line.rstrip("\n"))):
                cfg.setdefault(m.group(1), m.group(2))
    return cfg


def used_slots(cfg: dict[str, str], tools: list[int] | None = None) -> list[int]:
    """Filament slots (0-based) the slice uses: those with filament weight, else the tool changes."""
    grams = [calibration.number(g) or 0 for g in _slots(cfg.get("filament used [g]", ""))]
    return [i for i, g in enumerate(grams) if g > 0] or sorted(set(tools or []))


def _known(lst: list[str], i: int) -> str:
    return lst[i] if i < len(lst) else ""


def presets(cfg: dict[str, str]) -> list[str]:
    """Filament preset name per slot; names may contain commas or semicolons inside their quotes."""
    return calibration.names(cfg.get("filament_settings_id", ""))


def parents(cfg: dict[str, str]) -> list[str]:
    """Parent preset of each filament slot's preset ('' when it is a system preset itself)."""
    names = presets(cfg)
    # note: inherits_group lists the print preset's parent, then one per filament, then the printer's
    group = calibration.names(cfg.get("inherits_group", ""))
    return group[1 : 1 + len(names)] if len(group) == len(names) + 2 else [""] * len(names)


def _size_line(cfg: dict[str, str], i: int) -> str:
    v = calibration.slot_values(cfg, i)
    parts = [f"flow {calibration.fmt(v['flow_ratio'])}" if "flow_ratio" in v else "flow ?"]
    if "shrink" in v and not calibration.same(v["shrink"], 100):
        parts.append(f"shrink {calibration.fmt(v['shrink'])}%")
    parts.append(f"fan max {calibration.fmt(v['fan_max'])}%" if "fan_max" in v else "fan max ?")
    if "pressure_advance" in v:
        parts.append(f"PA {calibration.fmt(v['pressure_advance'])}")
    return ", ".join(parts)


def check(
    path: Path,
    records: dict[str, dict] | None = None,
    note: str = "",
    loaded: tuple[dict, dict] | None = None,
    live_pa: float | None = None,
) -> str:
    """Summary of a slice; with `records` (calibration.load()) also how it compares to calibration.
    `note` is added to the warnings, e.g. that some calibration entries couldn't be read.
    `loaded` (Moonraker's box and filament_rack) also checks each tool against what its CFS slot
    holds. `live_pa` is the pressure advance the printer holds now, for filaments the slice leaves
    it to."""
    cfg: dict[str, str] = {}
    tools: list[int] = []
    objs: dict[str, _Obj] = {}
    # important: OrcaSlicer writes each part's brim just before that part's EXCLUDE_OBJECT block,
    # outside it, so a brim section belongs to the next part that starts.
    brim: list[tuple[str, list[tuple[float, float]]]] = []
    x = y = z = 0.0
    layer, feature, current, first_tool_line = 0, "", None, None
    with path.open(errors="replace") as fh:
        for n, line in enumerate(fh):
            c = line[0] if line else ""
            if c == ";":
                if line.startswith(";TYPE:"):
                    was, feature = feature, line[6:].strip().lower()
                    if layer == 1 and feature.startswith("brim") and not was.startswith("brim"):
                        brim.append(("", []))
                elif line.startswith(";LAYER_CHANGE"):
                    layer += 1
                elif m := SETTING.match(line.rstrip("\n")):
                    cfg.setdefault(m.group(1), m.group(2))
                continue
            if c == "G" and line[:3] in ("G1 ", "G0 ", "G2 ", "G3 "):
                e = None
                for a, v in AXIS.findall(line):
                    if a == "X":
                        x = float(v)
                    elif a == "Y":
                        y = float(v)
                    elif a == "Z":
                        z = float(v)
                    else:
                        e = float(v)
                if e is None or e <= 0 or layer == 0:
                    continue
                if feature.startswith(("brim", "skirt")):
                    if layer == 1 and feature.startswith("brim") and brim:
                        brim[-1][1].append((x, y))
                elif current:
                    o = objs[current]
                    o.top = max(o.top, z)
                    if layer == 1:
                        o.grow(x, y)
            elif c == "T" and line[1:2].isdigit():
                tools.append(int(line[1:].split()[0]))
                if first_tool_line is None:
                    first_tool_line = n
            elif line.startswith("EXCLUDE_OBJECT_START") and (m := OBJECT_NAME.search(line)):
                current = m.group(1)
                objs.setdefault(current, _Obj())
                brim = [(owner or current, pts) for owner, pts in brim]
            elif line.startswith("EXCLUDE_OBJECT_END"):
                current = None

    grams = [calibration.number(g) or 0 for g in _slots(cfg.get("filament used [g]", ""))]
    used = used_slots(cfg, tools)
    names, types = presets(cfg), _slots(cfg.get("filament_type", ""))
    nozzle = _slots(cfg.get("nozzle_temperature", ""))
    bed_type = cfg.get("curr_bed_type", "")
    beds = _slots(cfg.get(BED_KEYS.get(bed_type, "hot_plate_temp"), ""))

    def at(lst: list[str], i: int) -> str:
        return lst[i] if i < len(lst) else "?"

    out = [
        (
            f"file: {path.name} | {cfg.get('estimated printing time (normal mode)', '?')}"
            f" | {cfg.get('total filament used [g]', '?')} g | {cfg.get('total layers count', layer)} layers"
            f" at {cfg.get('layer_height', '?')} mm (first {cfg.get('initial_layer_print_height', '?')} mm)"
        )
    ]
    for i in used:
        g = f"{grams[i]:g} g" if i < len(grams) else "?"
        out.append(
            f"slot {slot_name(i)} (T{i}): {at(names, i)} [{at(types, i)}], "
            f"nozzle {at(nozzle, i)}°C, bed {at(beds, i)}°C, {g}; {_size_line(cfg, i)}"
        )
    out.append(
        f"size: hole compensation {cfg.get('xy_hole_compensation', '?')} mm"
        f" | contour compensation {cfg.get('xy_contour_compensation', '?')} mm"
        f" | elephant foot {cfg.get('elefant_foot_compensation', '?')} mm"
        f" | first layer flow {cfg.get('first_layer_flow_ratio', '?')}"
        " (settings on single parts aren't in the G-code: check them in OrcaSlicer)"
    )
    out.append(
        f"bed: {bed_type or '?'} | nozzle {cfg.get('nozzle_diameter', '?')} mm {cfg.get('nozzle_type', '')}"
        f" | brim {cfg.get('brim_type', '?')} {cfg.get('brim_width', '?')} mm"
        f" | supports {'on' if cfg.get('enable_support') == '1' else 'off'}"
    )
    travel = calibration.slot_values(cfg, used[0]) if used else {}
    out.append(
        "travel: "
        + " | ".join(
            calibration.show(k, travel[k]) if k in travel else f"{k.replace('_', ' ')} ?"
            for k in ("retraction", "z_hop", "z_hop_type", "wipe_on_loops")
        )
    )
    tool_note = f"tool changes: {len(tools)}"
    if first_tool_line is not None:
        tool_note += f" (starts with T{tools[0]}; remove that line to print from the spool holder)"
    out.append(tool_note)
    cfs_warnings: list[str] = []
    if loaded is not None:
        box, rack = loaded
        colours = _slots(cfg.get("filament_colour", ""))
        if not cfs.has_cfs(box):
            out.append("CFS: none connected, so it prints from the spool holder")
        else:
            have = {s["slot"]: s for s in cfs.slots(box, rack)}
            parts = []
            for i in used:
                tnn = cfs.tool_slot(i, box)
                s = have.get(tnn)
                if s is None:
                    held = "nothing (no such unit)"
                else:
                    held = f"{s['material'] or '?'} {s['colour']}" if s["colour"] else "nothing (empty)"
                parts.append(f"T{i} → {tnn} holds {held}")
            out.append("CFS: " + "; ".join(parts))
        for level, text in cfs.compare([(i, _known(types, i), _known(colours, i)) for i in used], box, rack):
            if level == "warn":
                cfs_warnings.append(text)
            else:
                out.append(f"note: {text}")

    reaches = _brims(objs, brim)
    warnings = list(cfs_warnings)
    if objs:
        out.append(f"objects ({len(objs)}):")
    for name, o in objs.items():
        if o.base[0] == math.inf:
            out.append(f"  {name}: no first-layer extrusion found")
            continue
        w, d = o.size
        reach = reaches.get(name, 0.0)
        out.append(
            f"  {name}: base {w:.0f}×{d:.0f} mm, {o.top:.0f} mm tall, "
            + (f"brim {reach:.0f} mm" if reach else "no brim")
        )
        if o.top >= TALL_RATIO * max(min(w, d), 1) and reach < MIN_BRIM_MM:
            warnings.append(
                f"{name} is {o.top:.0f} mm tall on a {min(w, d):.0f} mm wide base with "
                + ("no brim" if not reach else f"only a {reach:.0f} mm brim")
                + ": it may tip over"
            )
    bed_temps = {at(beds, i) for i in used}
    if len(bed_temps) > 1:
        warnings.append(f"filaments want different bed temperatures ({', '.join(sorted(bed_temps))}°C)")
    abrasive = [at(types, i) for i in used if re.search(r"CF|GF", at(types, i))]
    if abrasive and cfg.get("nozzle_type", "") == "brass":
        warnings.append(f"{', '.join(abrasive)} is abrasive and the nozzle is set to brass")
    enabled = _slots(cfg.get("enable_pressure_advance", ""))
    for i in used:
        if _known(enabled, i).strip() == "0":
            # important: the slice then sends no SET_PRESSURE_ADVANCE, and Klipper keeps whatever
            # the last print or command set, e.g. a PLA value carried over to PETG
            now = f" (now {live_pa:g})" if live_pa is not None else ""
            warnings.append(
                f"slot {slot_name(i)}: pressure advance is off in this slice, so the printer keeps the "
                f"value it holds when the print starts{now}, perhaps another filament's; calibrate it "
                "for this filament and turn it on in its preset"
            )
    if records is not None:
        par = parents(cfg)
        for i in used:
            for w in calibration.compare(records, at(names, i), at(par, i), calibration.slot_values(cfg, i)):
                warnings.append(f"slot {slot_name(i)}: {w}")
    if note:
        warnings.append(note)
    out.append("warnings:\n" + "\n".join(f"  - {w}" for w in warnings) if warnings else "warnings: none")
    return "\n".join(out)
