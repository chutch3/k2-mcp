import asyncio

import pytest

from k2_mcp import calibration as calib
from k2_mcp import server


def idle(
    state: str = "standby", homed: str = "xy", refusal: str | None = None, nozzle: float = 30, z: float = 128
):
    async def fake() -> tuple[dict, str | None]:
        th = {
            "position": [0, 0, z, 0],
            "homed_axes": homed,
            "axis_minimum": [0, 0, 0, 0],
            "axis_maximum": [255, 259, 260, 0],
        }
        return {"ps": {"state": state}, "s": {"toolhead": th, "extruder": {"temperature": nozzle}}}, refusal

    return fake


@pytest.fixture
def printer(monkeypatch):
    sent: list[str] = []
    seen = {"filament": True, "hot": True}

    async def gcode(script: str, wait: float = 120) -> str | None:
        sent.append(script)
        if script.startswith("M109") and not seen["hot"]:
            return None
        return "ok"

    async def photo(*a, **kw) -> str:
        sent.append("PHOTO")
        return "frame"

    async def query(*objs):
        return {
            "filament_switch_sensor filament_sensor": {"filament_detected": seen["filament"]},
            "toolhead": {"position": [0, 0, 5, 0], "homed_axes": "xyz"},
        }

    async def state(*a, **kw):
        return {}

    monkeypatch.setattr(server, "_gcode", gcode)
    monkeypatch.setattr(server, "_photo", photo)
    monkeypatch.setattr(server, "_query", query)
    monkeypatch.setattr(server, "_state", state)
    monkeypatch.setattr(server, "_format", lambda st: "status")
    monkeypatch.setattr(server, "_idle_state", idle())
    return sent, seen


def test_runs_the_whole_test_and_cleans_up(printer):
    sent, _ = printer
    out = asyncio.run(server.moisture_test(nozzle=260, mm=50, speed=2))
    assert sent[0] == "M109 S260"
    assert sent[1] == "G90\nG1 X127.5 Y129.5 F3000\nM400"
    assert "G1 E50 F120" in sent[2]
    assert sent[3].startswith("SET_PIN PIN=fan0 VALUE=255")
    assert sent[4:6] == ["PHOTO", "PHOTO"]
    assert sent[6:] == ["BOX_GO_TO_EXTRUDE_POS\nBOX_NOZZLE_CLEAN", "M104 S0"]
    assert any("popping" in str(o) for o in out)


def test_uses_the_calibrated_temperature(printer):
    sent, _ = printer
    calib.save({"PETG CF @K2": calib.stamp({"nozzle": 255.0})})
    asyncio.run(server.moisture_test(filament="PETG CF @K2"))
    assert sent[0] == "M109 S255"


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({}, "give nozzle="),
        ({"filament": "Unknown @K2"}, "no calibrated nozzle temperature"),
        ({"nozzle": 120}, "nozzle must be"),
        ({"nozzle": 260, "mm": 500}, "mm must be"),
        ({"nozzle": 260, "speed": 20}, "speed must be"),
    ],
)
def test_refuses_bad_arguments_without_touching_the_printer(printer, kwargs, why):
    sent, _ = printer
    out = asyncio.run(server.moisture_test(**kwargs))
    assert isinstance(out, str) and out.startswith("refused") and why in out
    assert sent == []


@pytest.mark.parametrize(
    ("fake", "why"),
    [
        (idle(state="printing"), "a print is active"),
        (idle(refusal="refused: busy"), "busy"),
        (idle(homed=""), "not homed"),
    ],
)
def test_refuses_when_the_printer_isnt_ready(monkeypatch, printer, fake, why):
    sent, _ = printer
    monkeypatch.setattr(server, "_idle_state", fake)
    out = asyncio.run(server.moisture_test(nozzle=260))
    assert isinstance(out, str) and why in out
    assert sent == []


def test_refuses_without_filament_at_the_toolhead(printer):
    sent, seen = printer
    seen["filament"] = False
    out = asyncio.run(server.moisture_test(nozzle=260))
    assert "load the slot first" in out
    assert sent == []


def test_heater_goes_off_but_no_wipe_when_it_never_got_hot(printer):
    sent, seen = printer
    seen["hot"] = False
    out = asyncio.run(server.moisture_test(nozzle=260))
    assert sent == ["M109 S260", "M104 S0"]
    assert any("hadn't reached" in str(o) for o in out)


def test_raise_bed_homes_z_while_cool_then_raises_and_lowers_it(printer):
    sent, _ = printer
    asyncio.run(server.moisture_test(nozzle=260, raise_bed=True))
    assert sent[0] == "G28 Z"
    assert sent[1] == "G90\nG1 X127.5 Y129.5 F3000\nG1 Z30 F600\nM400"
    assert sent[2] == "M109 S260"
    # note: unhomed before, so the bed goes back down to the park height, then the wipe
    assert sent[-3:] == ["G90\nG1 Z100.0 F600\nM400", "BOX_GO_TO_EXTRUDE_POS\nBOX_NOZZLE_CLEAN", "M104 S0"]


def test_raise_bed_returns_to_the_known_z_when_already_homed(monkeypatch, printer):
    sent, _ = printer
    monkeypatch.setattr(server, "_idle_state", idle(homed="xyz", z=128))
    asyncio.run(server.moisture_test(nozzle=260, raise_bed=True))
    assert "G28 Z" not in sent
    assert "G90\nG1 Z128.0 F600\nM400" in sent


def test_raise_bed_refuses_to_home_with_a_hot_nozzle(monkeypatch, printer):
    sent, _ = printer
    monkeypatch.setattr(server, "_idle_state", idle(nozzle=200))
    out = asyncio.run(server.moisture_test(nozzle=260, raise_bed=True))
    assert "below 150" in out
    assert sent == []


def test_bed_stays_put_without_raise_bed(printer):
    sent, _ = printer
    asyncio.run(server.moisture_test(nozzle=260))
    assert not any("Z" in c.split("\n")[-2] for c in sent if c.startswith("G90"))
    assert "G28 Z" not in sent
