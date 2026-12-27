"""Shared helpers: small OrcaSlicer-style G-code files written to a temp dir."""

import os
import tempfile
from pathlib import Path

import pytest

# important: set before any k2_mcp import so tests never read or write the real ~/.config/k2-mcp
os.environ["K2_CONFIG_DIR"] = tempfile.mkdtemp(prefix="k2-mcp-test-")
os.environ.pop("K2_NTFY", None)

HEADER = {
    "filament_settings_id": '"PETG CF @K2";"PLA @System"',
    "inherits_group": '"0.2mm Std @K2";"PETG CF @System";;"K2 0.4 nozzle"',
    "filament_type": "PETG-CF;PLA",
    "filament used [g]": "12.5, 0.00",
    "filament_flow_ratio": "0.812,0.98",
    "fan_max_speed": "50,100",
    "nozzle_temperature": "270,220",
    "pressure_advance": "0.02,0.04",
    "enable_pressure_advance": "0,1",
    "filament_shrink": "100%,100%",
    "xy_hole_compensation": "0.1",
    "xy_contour_compensation": "0",
    "elefant_foot_compensation": "0.15",
    "first_layer_flow_ratio": "1",
    "curr_bed_type": "High Temp Plate",
    "hot_plate_temp": "70,60",
}


def square(cx: float, cy: float, half: float, e: float = 0.05) -> list[str]:
    """One closed extruded loop around (cx, cy), starting with a travel to its first corner."""
    pts = [(cx - half, cy - half), (cx + half, cy - half), (cx + half, cy + half), (cx - half, cy + half)]
    lines = [f"G1 X{pts[0][0]:.3f} Y{pts[0][1]:.3f} F12000"]
    lines += [f"G1 X{x:.3f} Y{y:.3f} E{e}" for x, y in [*pts[1:], pts[0]]]
    return lines


@pytest.fixture
def gcode(tmp_path: Path):
    """Write a G-code file: gcode(body_lines, **setting_overrides) -> path."""

    def make(body: list[str] | None = None, name: str = "part.gcode", **settings: str) -> Path:
        cfg = {**HEADER, **{k.replace("__", " "): v for k, v in settings.items()}}
        lines = ["; HEADER_BLOCK_START", "; HEADER_BLOCK_END", "T0"]
        lines += (
            body
            if body is not None
            else [
                "EXCLUDE_OBJECT_START NAME=part",
                ";LAYER_CHANGE",
                ";Z:0.2",
                ";TYPE:Outer wall",
                *square(100, 100, 10),
                "EXCLUDE_OBJECT_END NAME=part",
            ]
        )
        lines += ["; EXECUTABLE_BLOCK_END", "; CONFIG_BLOCK_START"]
        lines += [f"; {k} = {v}" for k, v in cfg.items()]
        lines += ["; CONFIG_BLOCK_END"]
        p = tmp_path / name
        p.write_text("\n".join(lines) + "\n")
        return p

    return make


@pytest.fixture(autouse=True)
def _restore_environ():
    """config.load_env writes os.environ directly; undo that after every test."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)
