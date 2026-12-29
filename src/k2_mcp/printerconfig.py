"""Reading the printer's loaded Klipper configuration (configfile.settings), read-only."""

import difflib
import re

VALUE_CHARS = 300
MANY = 12  # note: more matches than this lists only their names
SECRET = re.compile(r"pass|token|secret|api_?key|auth", re.IGNORECASE)


def _value(key: str, value, full: bool) -> str:
    if SECRET.search(key):
        return "(hidden)"
    text = str(value).strip()
    if not full and len(text) > VALUE_CHARS:
        return text[:VALUE_CHARS] + f"… ({len(text)} characters; full=True for all)"
    return text


def _section(name: str, values: dict, key: str, full: bool) -> list[str]:
    keys = [k for k in values if k.lower() == key.lower()] or [k for k in values if key.lower() in k.lower()]
    if key and not keys:
        return [f"[{name}] has no setting matching {key!r}; it has: {', '.join(values)}"]
    out = [f"[{name}]"]
    for k in keys if key else values:
        v = _value(k, values[k], full)
        out.append(f"  {k}:" + ("\n    " + v.replace("\n", "\n    ") if "\n" in v else f" {v}"))
    return out


def overview(settings: dict) -> str:
    """Every section name, the ones sharing a kind (gcode_macro, temperature_sensor, ...) grouped."""
    groups: dict[str, list[str]] = {}
    for name in settings:
        kind, _, rest = name.partition(" ")
        groups.setdefault(kind if rest else "", []).append(rest or name)
    out = [f"{len(settings)} sections"]
    if "" in groups:
        out.append("  " + ", ".join(groups.pop("")))
    for kind, names in sorted(groups.items()):
        out.append(f"  {kind} ({len(names)}): {', '.join(names)}")
    return "\n".join(out)


def describe(settings: dict, section: str = "", key: str = "", full: bool = False) -> str:
    """One section's settings (or one key), found by exact or partial name; the overview without one."""
    if not section:
        return overview(settings)
    want = section.lower().strip()
    found = [n for n in settings if n.lower() == want] or [n for n in settings if want in n.lower()]
    if not found:
        near = difflib.get_close_matches(want, [n.lower() for n in settings], n=5, cutoff=0.5)
        return f"no section matching {section!r}" + (f"; close: {', '.join(near)}" if near else "")
    if len(found) > MANY:
        return f"{len(found)} sections match {section!r}; name one: {', '.join(found)}"
    out: list[str] = []
    for name in found:
        out += _section(name, settings[name], key, full)
    return "\n".join(out)
