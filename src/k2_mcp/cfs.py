"""What the CFS units and the spool holder hold, and how a slice's tools map onto them.

A K2 can run with no CFS (one spool on the holder at the back) or with up to four CFS units of
four slots each (T1A-T4D, 16 colours). Moonraker's `box` object reports the units and
`filament_rack` the spool holder. A G-code tool Tn is slot n % 4 of unit n // 4 + 1, unless the
printer's colour map sends it elsewhere.
"""

import re

UNITS = ("T1", "T2", "T3", "T4")
LETTERS = "ABCD"
SPOOL = "spool"
UNSET = ("", "-1", "None", None)
# note: RGB distance under which two colours count as the same filament colour
SAME_COLOUR = 60


def hex_colour(v) -> str | None:
    """A printer colour value as #RRGGBB: '0fc9da9' -> '#FC9DA9', '-1' -> None."""
    v = str(v or "").strip().lstrip("#")
    if v in UNSET or len(v) < 6 or not re.fullmatch(r"[0-9a-fA-F]+", v):
        return None
    return "#" + v[-6:].upper()


def _materials(box: dict) -> dict[str, str]:
    """Slot -> material name from the box's same_material list ([code, colour, [slots], name])."""
    out: dict[str, str] = {}
    for entry in box.get("same_material") or []:
        if not isinstance(entry, list) or len(entry) < 4:
            continue
        for slot in entry[2] or []:
            if isinstance(slot, str) and entry[3]:
                out[slot] = str(entry[3])
    return out


def has_cfs(box: dict) -> bool:
    """Whether any CFS unit is connected."""
    return any(_unit_present(box.get(u)) for u in UNITS)


def _unit_present(u) -> bool:
    if not isinstance(u, dict) or u.get("state") in UNSET:
        return False
    return any(c not in UNSET for c in (u.get("color_value") or []))


def slots(box: dict | None, rack: dict | None = None) -> list[dict]:
    """Every slot the printer reports, in order: CFS units first, then the spool holder.

    Each is {"slot": "T1A" or "spool", "unit": 1-4 or 0, "colour": "#RRGGBB" or None,
    "material": "PLA" or None}; colour and material are None for an empty or unset slot.
    The spool holder is listed only when it has a colour or material set.
    """
    box, out = box or {}, []
    names = _materials(box)
    for n, unit in enumerate(UNITS, 1):
        u = box.get(unit)
        if not isinstance(u, dict) or not _unit_present(u):
            continue
        cols, kinds = u.get("color_value") or [], u.get("material_type") or []
        for i, letter in enumerate(LETTERS):
            tnn = f"{unit}{letter}"
            colour = hex_colour(cols[i]) if i < len(cols) else None
            kind = kinds[i] if i < len(kinds) else None
            material = names.get(tnn) or (None if kind in UNSET else "unknown material")
            out.append({"slot": tnn, "unit": n, "colour": colour, "material": material if colour else None})
    rack = rack or {}
    colour = hex_colour(rack.get("color_value"))
    if colour or rack.get("material_type") not in UNSET:
        out.append({"slot": SPOOL, "unit": 0, "colour": colour, "material": None})
    return out


def tool_slot(tool: int, box: dict | None = None) -> str:
    """The slot a G-code tool feeds from: 0 -> 'T1A', 5 -> 'T2B', through the printer's map."""
    tnn = f"T{tool // 4 + 1}{LETTERS[tool % 4]}"
    mapped = ((box or {}).get("map") or {}).get(tnn)
    return mapped if isinstance(mapped, str) and re.fullmatch(r"T[1-4][A-D]", mapped) else tnn


def family(material: str) -> str:
    """The base polymer of a filament type: 'PETG-CF' -> 'PETG', 'PLA+' -> 'PLA'."""
    m = re.match(r"[A-Z]+", material.upper().strip())
    return m.group(0) if m else material.upper().strip()


def _distance(a: str, b: str) -> float:
    pa = [int(a[i : i + 2], 16) for i in (1, 3, 5)]
    pb = [int(b[i : i + 2], 16) for i in (1, 3, 5)]
    return sum((x - y) ** 2 for x, y in zip(pa, pb, strict=True)) ** 0.5


def compare(
    tools: list[tuple[int, str, str]], box: dict | None, rack: dict | None = None
) -> list[tuple[str, str]]:
    """How a slice's tools match what is loaded: (level, text), level 'warn' or 'note'.

    tools: (tool number, filament type, colour #RRGGBB) per tool the slice uses.
    warn: the slot doesn't exist, is empty, or holds a different material family.
    note: the same family in another variant, or a different colour.
    """
    box = box or {}
    found = {s["slot"]: s for s in slots(box, rack)}
    out: list[tuple[str, str]] = []
    if not has_cfs(box):
        if any(t > 0 for t, _, _ in tools):
            out.append(("warn", "the slice uses more than one filament but no CFS is connected"))
        return out
    units = {s["unit"] for s in found.values() if s["unit"]}
    for tool, ftype, fcolour in tools:
        tnn = tool_slot(tool, box)
        where = f"T{tool} feeds from {tnn}"
        s = found.get(tnn)
        if s is None:
            have = ", ".join(f"CFS {u}" for u in sorted(units))
            out.append(("warn", f"{where}, but there is no CFS {tnn[1]} (connected: {have})"))
            continue
        if not s["colour"]:
            out.append(("warn", f"{where}, which the CFS reports empty"))
            continue
        have, want = s["material"] or "", ftype or ""
        if have and want and have != "unknown material":
            if family(have) != family(want):
                out.append(("warn", f"{where}: the slice is for {want} but {tnn} holds {have}"))
            elif re.sub(r"\W", "", have.upper()) != re.sub(r"\W", "", want.upper()):
                out.append(("note", f"{where}: the slice is for {want}, {tnn} is set to {have}"))
        want_colour = hex_colour(fcolour)
        if want_colour and _distance(want_colour, s["colour"]) > SAME_COLOUR:
            out.append(("note", f"{where}: the slice's colour is {want_colour}, {tnn} holds {s['colour']}"))
    return out


def first_tool(text: str) -> int | None:
    """The first tool change (a line 'Tn') in G-code text, None when there is none."""
    m = re.search(r"^T(\d+)\s*$", text, re.MULTILINE)
    return int(m.group(1)) if m else None
