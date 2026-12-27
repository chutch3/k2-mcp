"""Sizes a slice will print at one height: each part's outside and its holes, read from the outer walls.

The outer wall's centre line runs half a line width inside the material. Material surrounds a
hole, so a hole is its toolpath loop minus one line width; a part's outside is its loop plus one.
These are the designed sizes after the slicer's compensation and before the printer's own error,
so they are what to compare caliper readings with.
"""

import itertools
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

AXIS = re.compile(r"([XYEIJ])(-?[\d.]+)")
OBJECT_NAME = re.compile(r"NAME=(\S+)")
ROUND_MAX, HEX_RANGE = 1.04, (1.12, 1.19)
ARC_STEP_MM = 0.5
MAX_LISTED, MAX_OUTSIDES = 12, 3
MIN_FEATURE_MM, BROKEN_MM = 1.0, 10.0
Point = tuple[float, float]


@dataclass
class _Part:
    box: list[float] = field(default_factory=lambda: [math.inf, math.inf, -math.inf, -math.inf])
    top: float = 0.0
    loops: list[list[Point]] = field(default_factory=list)
    width: float = 0.4

    def grow(self, x: float, y: float) -> None:
        b = self.box
        b[0], b[1], b[2], b[3] = min(b[0], x), min(b[1], y), max(b[2], x), max(b[3], y)


def _arc(x0: float, y0: float, x1: float, y1: float, i: float, j: float, cw: bool) -> list[Point]:
    """Points along a G2 (cw) / G3 arc from (x0, y0) to (x1, y1) around (x0+i, y0+j)."""
    cx, cy = x0 + i, y0 + j
    r = math.hypot(i, j)
    a0, a1 = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
    sweep = a1 - a0
    if cw and sweep >= 0:
        sweep -= 2 * math.pi
    elif not cw and sweep <= 0:
        sweep += 2 * math.pi
    n = max(2, math.ceil(abs(sweep) * r / ARC_STEP_MM))
    turns = (a0 + sweep * k / n for k in range(1, n))
    return [*((cx + r * math.cos(a), cy + r * math.sin(a)) for a in turns), (x1, y1)]


def _length(poly: list[Point]) -> float:
    return sum(math.dist(a, b) for a, b in itertools.pairwise(poly))


def _near(pt: Point, poly: list[Point], tol: float) -> bool:
    """Whether a point lies within tol mm of a polyline."""
    px, py = pt
    for (ax, ay), (bx, by) in itertools.pairwise(poly):
        dx, dy = bx - ax, by - ay
        t = (
            0.0
            if dx == dy == 0
            else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
        )
        if math.hypot(px - ax - t * dx, py - ay - t * dy) < tol:
            return True
    return False


def _closed(loops: list[list[Point]], width: float) -> tuple[list[list[Point]], int]:
    """Whole loops only: pieces split by a travel joined end to start, partial laps and repeats dropped.
    Also how many long pieces stayed open (a wall broken up by text or a seam, so not measured)."""
    gap = 2 * width
    pieces = [list(L) for L in loops]
    joined = True
    while joined:
        joined = False
        for a in pieces:
            if math.dist(a[0], a[-1]) < gap:
                continue
            b = next(
                (
                    b
                    for b in pieces
                    if b is not a and math.dist(b[0], b[-1]) >= gap and math.dist(a[-1], b[0]) < gap
                ),
                None,
            )
            if b is not None:
                a += b
                pieces.remove(b)
                joined = True
                break
    out: list[list[Point]] = []
    broken = 0
    for L in pieces:
        if math.dist(L[0], L[-1]) >= gap:
            # note: the rest of a scarf seam's second lap retraces a whole loop; that isn't broken
            mid = L[len(L) // 2]
            whole = [M for M in pieces if math.dist(M[0], M[-1]) < gap]
            broken += _length(L) > BROKEN_MM and not any(_near(mid, M, gap) for M in whole)
            continue
        if _length(L) < 3 * width:
            continue
        c, w = _centre(L), _widths(L)
        if not any(math.dist(c, _centre(M)) < width and abs(w[0] - _widths(M)[0]) < width for M in out):
            out.append(L)
    return out, broken


def layers(path: Path) -> list[float]:
    """Heights of the layers OrcaSlicer marked with ';Z:'."""
    out: list[float] = []
    with path.open(errors="replace") as fh:
        for line in fh:
            if line.startswith(";Z:"):
                z = float(line[3:])
                if not out or z != out[-1]:
                    out.append(z)
    return out


WALLS = ("outer wall", "overhang wall")
PRINTING_OBJECT = "; printing object "


def _read(path: Path, at: float, fallback: str = "") -> tuple[dict[str, _Part], str]:
    """Outer-wall loops of every part on the layer at height `at`, and each part's overall extent.

    Parts come from EXCLUDE_OBJECT blocks, else '; printing object' comments, else `fallback`
    (one part for the whole plate). Also returns OrcaSlicer's wall_direction setting ('' if absent).
    """
    parts: dict[str, _Part] = {}
    x = y = z = 0.0
    feature, width, current = "", 0.4, fallback or None
    absolute_e, last_e, labelled = False, 0.0, False
    wall_direction = ""
    loop: list[Point] = []
    # note: an overhang stretch only counts as outer wall when the loop also has real outer wall
    has_outer = False

    def close() -> None:
        nonlocal has_outer
        if current and len(loop) >= 4 and has_outer:
            parts.setdefault(current, _Part()).loops.append(loop.copy())
        loop.clear()
        has_outer = False

    def start(name: str) -> None:
        nonlocal current
        close()
        current = name
        parts.setdefault(current, _Part())

    with path.open(errors="replace") as fh:
        for line in fh:
            c = line[:1]
            if c == ";":
                if line.startswith(";TYPE:"):
                    was, feature = feature, line[6:].strip().lower()
                    # important: OrcaSlicer labels the overhanging stretch of an outer loop
                    # 'Overhang wall' mid-loop, with no travel; that doesn't end the loop
                    if not (was in WALLS and feature in WALLS):
                        close()
                elif line.startswith(";Z:"):
                    close()
                    z = float(line[3:])
                elif line.startswith(";WIDTH:") and feature == "outer wall":
                    width = float(line[7:])
                elif line.startswith("; wall_direction = "):
                    wall_direction = line.split("=", 1)[1].strip()
                elif not labelled and line.startswith(PRINTING_OBJECT):
                    start(line[len(PRINTING_OBJECT) :].strip())
                elif not labelled and line.startswith("; stop printing object"):
                    close()
                    current = fallback or None
                continue
            if c == "G" and line[:3] in ("G1 ", "G0 ", "G2 ", "G3 "):
                v = dict(AXIS.findall(line.split(";", 1)[0]))
                nx, ny = float(v.get("X", x)), float(v.get("Y", y))
                e = float(v["E"]) if "E" in v else None
                if e is not None and absolute_e:
                    e, last_e = e - last_e, e
                arc = line[:2] in ("G2", "G3") and ("I" in v or "J" in v)
                moved = (nx, ny) != (x, y) or arc
                extruding = e is not None and e > 0 and moved
                if extruding and current and feature in WALLS:
                    part = parts.setdefault(current, _Part())
                    if arc:
                        pts = _arc(x, y, nx, ny, float(v.get("I", 0)), float(v.get("J", 0)), line[:2] == "G2")
                    else:
                        pts = [(nx, ny)]
                    for px, py in pts:
                        part.grow(px, py)
                    part.top = max(part.top, z)
                    if abs(z - at) < 1e-6:
                        if feature == "outer wall":
                            part.width = width
                            has_outer = True
                        if not loop:
                            loop.append((x, y))
                        for q in pts:
                            loop.append(q)
                            # important: a scarf seam laps a small loop twice while ramping; cut each
                            # lap where it comes back to its start so laps aren't one twisted polygon
                            if len(loop) > 3 and math.dist(q, loop[0]) < width and _length(loop) > 4 * width:
                                keep = has_outer
                                close()
                                has_outer = keep
                                loop.append(q)
                elif extruding or (moved and not extruding) or (e is not None and e < 0):
                    # note: a loop ends at a travel, a retraction or other extrusion; lines that only
                    # change speed (G1 F...) or height leave it open
                    close()
                x, y = nx, ny
            elif line.startswith("M82"):
                absolute_e = True
            elif line.startswith("M83"):
                absolute_e = False
            elif line.startswith("G92") and "E" in line:
                last_e = float(dict(AXIS.findall(line)).get("E", 0))
            elif line.startswith("EXCLUDE_OBJECT_START") and (m := OBJECT_NAME.search(line)):
                labelled = True
                start(m.group(1))
            elif line.startswith("EXCLUDE_OBJECT_END"):
                close()
                current = None
    close()
    return parts, wall_direction


def _inside(pt: Point, poly: list[Point]) -> bool:
    """Whether a point lies inside a closed loop (ray casting)."""
    px, py = pt
    hit = False
    for (ax, ay), (bx, by) in zip(poly, poly[1:] + poly[:1], strict=True):
        if (ay > py) != (by > py) and px < ax + (py - ay) * (bx - ax) / (by - ay):
            hit = not hit
    return hit


def _depth(L: list[Point], loops: list[list[Point]]) -> int:
    """How many larger loops of the same part enclose this one."""
    size = abs(_area(L))
    return sum(1 for M in loops if M is not L and abs(_area(M)) > size and _inside(L[0], M))


def _area(poly: list[Point]) -> float:
    """Signed area: positive when the loop runs anticlockwise."""
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(poly, poly[1:] + poly[:1], strict=True)) / 2


def _extent(poly: list[Point], angle: float) -> float:
    ca, sa = math.cos(angle), math.sin(angle)
    proj = [px * ca + py * sa for px, py in poly]
    return max(proj) - min(proj)


def _widths(poly: list[Point]) -> tuple[float, float, float]:
    """A loop's narrowest width, its width at right angles to that, and its widest, in mm."""
    spans = [_extent(poly, math.radians(d)) for d in range(180)]
    best = min(range(180), key=spans.__getitem__)
    return spans[best], spans[(best + 90) % 180], max(spans)


def _centre(poly: list[Point]) -> Point:
    return sum(p[0] for p in poly) / len(poly), sum(p[1] for p in poly) / len(poly)


def describe_hole(narrow: float, across: float, widest: float) -> str:
    """'round Ø6.20', 'hex 6.20 across flats' or '3.00×8.00' from a hole's widths."""
    ratio = widest / narrow if narrow > 0 else math.inf
    if ratio <= ROUND_MAX:
        return f"round Ø{narrow:.2f}"
    if HEX_RANGE[0] <= ratio <= HEX_RANGE[1]:
        return f"hex {narrow:.2f} across flats"
    return f"{narrow:.2f}×{across:.2f}"


def features(path: Path, z: float | None = None, part: str = "") -> str:
    zs = layers(path)
    if not zs:
        return "no layer markers (;Z:) in this file; was it sliced by OrcaSlicer?"
    want = zs[-1] / 2 if z is None else z
    at = min(zs, key=lambda h: (abs(h - want), h))
    parts, direction = _read(path, at)
    note = ""
    if not parts:
        parts, direction = _read(path, at, fallback="plate")
        note = " (no part labels in this file, so the whole plate is measured as one part)"
    if part:
        parts = {k: v for k, v in parts.items() if part.lower() in k.lower()}
        if not parts:
            return f"no part matching {part!r}"
    out = [
        (
            f"layer at z {at:g} mm (layer {zs.index(at) + 1} of {len(zs)}); sizes from the outer wall,"
            f" as designed (before printer error){note}:"
        )
    ]
    # note: OrcaSlicer runs outer contours anticlockwise and holes clockwise unless wall_direction is cw
    sign = -1 if direction.lower() == "cw" else 1
    for name, p in parts.items():
        if p.box[0] == math.inf:
            continue
        w = p.width
        whole = f"{p.box[2] - p.box[0] + w:.2f}×{p.box[3] - p.box[1] + w:.2f}"
        closed, broken = _closed(p.loops, w)
        loops = [L for L in closed if _widths(L)[0] - w >= MIN_FEATURE_MM]
        if not loops:
            out.append(f"  {name}: whole part {whole} mm, {p.top:g} mm tall; no outer wall at this height")
            continue
        # important: a loop inside an odd number of others is a hole. Direction is only a fallback for
        # loops inside nothing while the outside wall is broken up (text, seams) and can't enclose them.
        outside, holes = [], []
        for L in loops:
            d = _depth(L, loops)
            hole = d % 2 == 1 if d or not broken else sign * _area(L) < 0
            (holes if hole else outside).append(L)
        outside.sort(key=lambda L: abs(_area(L)), reverse=True)
        here = []
        for L in outside[:MAX_OUTSIDES]:
            xs, ys = [q[0] for q in L], [q[1] for q in L]
            narrow = _widths(L)[0]
            here.append(
                f"{max(xs) - min(xs) + w:.2f}×{max(ys) - min(ys) + w:.2f} (narrowest {narrow + w:.2f})"
            )
        if len(outside) > MAX_OUTSIDES:
            here.append(f"+{len(outside) - MAX_OUTSIDES} smaller")
        if broken:
            label = "closed outlines here (the outside wall is broken up and not measured)"
        else:
            label = "outside here"
        out.append(
            f"  {name}: {label} {', '.join(here) or 'none'} mm in X×Y; whole part {whole} mm,"
            f" {p.top:g} mm tall; {len(holes)} hole{'s' if len(holes) != 1 else ''}"
            + (f"; {broken} wall pieces too broken up to measure (text or seams)" if broken else "")
        )
        groups: dict[str, list[Point]] = {}
        for L in holes:
            narrow, across, widest = _widths(L)
            groups.setdefault(describe_hole(narrow - w, across - w, widest - w), []).append(_centre(L))
        for i, (shape, centres) in enumerate(sorted(groups.items(), key=lambda g: g[1][0])):
            if i == MAX_LISTED:
                out.append(f"    … {len(groups) - MAX_LISTED} more sizes")
                break
            where = ", ".join(f"({cx:.0f}, {cy:.0f})" for cx, cy in centres[:4])
            more = f" +{len(centres) - 4}" if len(centres) > 4 else ""
            out.append(f"    {len(centres)}× {shape} mm at {where}{more}")
    return "\n".join(out)
