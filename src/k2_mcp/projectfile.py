"""What an OrcaSlicer project (.3mf) stores that a G-code file doesn't: settings on single parts,
and its own copy of the presets it was saved with, which come back whenever it is opened."""

import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from k2_mcp import calibration
from k2_mcp.gcodecheck import parents, slot_name

MODEL_SETTINGS, PROJECT_SETTINGS = "Metadata/model_settings.config", "Metadata/project_settings.config"
MAX_BYTES = 20 * 1024 * 1024
# note: bookkeeping keys on objects and parts, not settings
NOT_SETTINGS = {"name", "extruder", "matrix", "source_file", "source_object_id", "source_volume_id"}
NOT_SETTINGS_PREFIX = ("source_offset_",)
PRESET_KEYS = ("xy_hole_compensation", "xy_contour_compensation", "elefant_foot_compensation")


def _meta(el: ElementTree.Element) -> dict[str, str]:
    return {m.get("key", ""): m.get("value", "") for m in el.findall("metadata")}


def _overrides(meta: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in meta.items() if k not in NOT_SETTINGS and not k.startswith(NOT_SETTINGS_PREFIX)}


def _read(z: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        info = z.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_BYTES:
        raise ValueError(f"{name} is too large to read ({info.file_size} bytes)")
    return z.read(name)


def as_gcode_settings(project: dict) -> dict[str, str]:
    """Project preset values in the text form G-code files use, so gcodecheck helpers apply."""
    out = {}
    for k, v in project.items():
        if isinstance(v, list):
            sep = ";" if k in ("filament_settings_id", "inherits_group", "filament_type") else ","
            out[k] = sep.join(f'"{x}"' if sep == ";" else str(x) for x in v)
        elif isinstance(v, str):
            out[k] = v
    return out


def _slot(meta: dict[str, str]) -> int | None:
    """0-based filament slot from an 'extruder' value; '0' or nothing means the object's default."""
    v = meta.get("extruder", "").strip()
    return int(v) - 1 if v.isdigit() and int(v) > 0 else None


def describe(path: Path, records: dict[str, dict] | None = None) -> str:
    """Per-part overrides by plate, plus the presets the project carries and how they match calibration."""
    with zipfile.ZipFile(path) as z:
        model, project = _read(z, MODEL_SETTINGS), _read(z, PROJECT_SETTINGS)
    out = [f"project {path.name}:"]
    used: set[int] = set()
    if model:
        root = ElementTree.fromstring(model)
        objects = {}
        for obj in root.findall("object"):
            meta = _meta(obj)
            slot = _slot(meta)
            if slot is not None:
                used.add(slot)
            parts = []
            for part in obj.findall("part"):
                pm = _meta(part)
                extra = _overrides(pm)
                pslot = _slot(pm)
                if pslot is not None:
                    used.add(pslot)
                    if pslot != slot:
                        extra = {"filament slot": slot_name(pslot), **extra}
                if extra:
                    parts.append((pm.get("name", "part"), extra))
            objects[obj.get("id")] = (meta.get("name", "?"), slot, _overrides(meta), parts)
        plates = []
        for plate in root.findall("plate"):
            pm = _meta(plate)
            ids = [_meta(i).get("object_id") for i in plate.findall("model_instance")]
            plates.append((f"plate {pm.get('plater_id', '?')} {pm.get('plater_name', '')}".strip(), ids))
        listed: set[str | None] = set()
        for title, ids in plates or [("all parts", list(objects))]:
            lines = []
            for oid in ids:
                if oid not in objects or oid in listed:
                    continue
                listed.add(oid)
                name, slot, own, parts = objects[oid]
                where = f" (slot {slot_name(slot)})" if slot is not None else ""
                if own:
                    lines.append(f"    {name}{where}: " + ", ".join(f"{k} {v}" for k, v in own.items()))
                for pname, extra in parts:
                    lines.append(f"    {name} › {pname}: " + ", ".join(f"{k} {v}" for k, v in extra.items()))
            out.append(f"  {title}:" + ("\n" + "\n".join(lines) if lines else " no per-part settings"))
    else:
        out.append("  no per-part settings file in this project")
    if project:
        data = json.loads(project)
        if not isinstance(data, dict):
            raise ValueError(f"{PROJECT_SETTINGS} isn't a settings object")
        cfg = as_gcode_settings(data)
        names = calibration.names(cfg.get("filament_settings_id", ""))
        par = parents(cfg)
        comp = ", ".join(f"{k} {cfg[k]}" for k in PRESET_KEYS if k in cfg)
        out.append(
            f"  stored print preset: {cfg.get('print_settings_id', '?')}" + (f" ({comp})" if comp else "")
        )
        for i in sorted(used) or range(len(names)):
            if i >= len(names):
                continue
            vals = calibration.slot_values(cfg, i)
            flow = calibration.fmt(vals["flow_ratio"]) if "flow_ratio" in vals else "?"
            line = f"  stored slot {slot_name(i)}: {names[i]} (flow {flow})"
            if records is not None:
                warns = calibration.compare(records, names[i], par[i] if i < len(par) else "", vals)
                line += "".join(f"\n    ! {w}" for w in warns)
            out.append(line)
        out.append(
            "  (OrcaSlicer loads these stored presets when the project opens, in place of your saved ones)"
        )
    return "\n".join(out)
