import math
import re
import zipfile

from conftest import square

from k2_mcp import calibration as calib
from k2_mcp import calmath, projectfile
from k2_mcp.gcodefeatures import describe_hole, features


def ring(cx: float, cy: float, r: float, sides: int, cw: bool, start: float = 0.0) -> list[str]:
    """A closed polygon loop; clockwise like OrcaSlicer prints holes, or anticlockwise for an outside."""
    step = (-1 if cw else 1) * 2 * math.pi / sides
    pts = [
        (cx + r * math.cos(start + k * step), cy + r * math.sin(start + k * step)) for k in range(sides + 1)
    ]
    return [f"G1 X{pts[0][0]:.4f} Y{pts[0][1]:.4f} F12000"] + [
        f"G1 X{x:.4f} Y{y:.4f} E0.05" for x, y in pts[1:]
    ]


def layer(z: float, walls: list[str]) -> list[str]:
    return [";LAYER_CHANGE", f";Z:{z:g}", ";TYPE:Outer wall", ";WIDTH:0.4", *walls]


def test_holes_and_outside_sizes_allow_for_the_line_width(gcode):
    # note: a 30 mm square outside (toolpath 29.6), a hex hole 6.2 across flats (toolpath 6.6) and
    # a 3 mm round hole (toolpath 3.4), drawn as 72-sided
    hex_r = 6.6 / 2 / math.cos(math.pi / 6)
    walls = [*square(100, 100, 14.8), *ring(95, 100, hex_r, 6, cw=True), *ring(106, 100, 1.7, 72, cw=True)]
    body = [
        "EXCLUDE_OBJECT_START NAME=block",
        *layer(0.2, walls),
        *layer(0.4, walls),
        "EXCLUDE_OBJECT_END NAME=block",
    ]
    out = features(gcode(body), z=0.4)
    assert "layer at z 0.4 mm (layer 2 of 2)" in out
    assert "outside here 30.00×30.00" in out and "2 holes" in out
    assert "hex 6.20 across flats" in out
    m = re.search(r"round Ø([\d.]+)", out)
    assert m and abs(float(m.group(1)) - 3.0) <= 0.02


def test_hole_shapes():
    assert describe_hole(6.0, 6.0, 6.02) == "round Ø6.00"
    assert describe_hole(6.0, 6.93, 6.93) == "hex 6.00 across flats"
    assert describe_hole(3.0, 8.0, 8.5) == "3.00×8.00"


def test_flow_pass_math():
    assert "= 0.855" in calmath.flow(0.95, -10, "pass1")
    assert "= 0.812" in calmath.flow(0.855, -5, "pass2")
    assert calmath.flow(0.9, 3, "pass1").startswith("refused")


def test_tolerance_reading():
    out = calmath.tolerance(0.2, 0.0)
    assert "0.2 = 6.40 mm" in out and "about 0.15" in out and "between 0.1 and 0.2" in out
    assert "snug sliding fit" in calmath.tolerance(0.05, 0.1)
    assert calmath.tolerance(0.15).startswith("refused")


MODEL = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2"><metadata key="name" value="barrel"/><metadata key="extruder" value="1"/>
    <metadata key="xy_contour_compensation" value="-1"/>
    <part id="1"><metadata key="name" value="barrel"/><metadata key="matrix" value="1 0 0 0"/>
      <metadata key="source_offset_x" value="3"/></part></object>
  <object id="4"><metadata key="name" value="stock"/><metadata key="extruder" value="1"/>
    <part id="3"><metadata key="name" value="stock"/></part></object>
  <plate><metadata key="plater_id" value="1"/><metadata key="plater_name" value="Barrel"/>
    <model_instance><metadata key="object_id" value="2"/></model_instance>
    <model_instance><metadata key="object_id" value="4"/></model_instance></plate>
</config>"""


def test_project_lists_part_settings_and_stored_presets(tmp_path):
    proj = tmp_path / "gun.3mf"
    stored = {
        "filament_settings_id": ["PETG CF @System"],
        "inherits_group": ["0.2mm @K2", "", "K2 0.4"],
        "filament_flow_ratio": ["0.95"],
        "xy_hole_compensation": "0",
        "print_settings_id": "0.2mm @K2",
    }
    with zipfile.ZipFile(proj, "w") as z:
        z.writestr(projectfile.MODEL_SETTINGS, MODEL)
        z.writestr(projectfile.PROJECT_SETTINGS, __import__("json").dumps(stored))
    recs = {"PETG CF @K2": calib.stamp({"flow_ratio": 0.812}, parent="PETG CF @System")}
    out = projectfile.describe(proj, recs)
    assert "plate 1 Barrel:" in out and "barrel (slot A): xy_contour_compensation -1" in out
    assert "stock" not in out and "source_offset" not in out
    assert "stored slot A: PETG CF @System (flow 0.95)" in out
    assert "not your calibrated preset PETG CF @K2" in out
