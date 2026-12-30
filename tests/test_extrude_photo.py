import asyncio

import pytest

from k2_mcp import server


def idle(homed: str = "xyz", nozzle: float = 245, target: float = 245, z: float = 128):
    async def fake() -> tuple[dict, str | None]:
        th = {
            "position": [0, 0, z, 0],
            "homed_axes": homed,
            "axis_minimum": [0, 0, 0, 0],
            "axis_maximum": [255, 259, 260, 0],
        }
        ex = {"temperature": nozzle, "target": target, "can_extrude": True}
        return {"ps": {"state": "standby"}, "s": {"toolhead": th, "extruder": ex}}, None

    return fake


@pytest.fixture
def printer(monkeypatch):
    sent: list[str] = []

    async def gcode(script: str, wait: float = 120) -> str:
        sent.append(script)
        return "ok"

    async def photo(*a, **kw) -> str:
        sent.append("PHOTO")
        return "frame"

    async def query(*objs):
        return {"filament_switch_sensor filament_sensor": {"filament_detected": True}}

    async def state(*a, **kw):
        return {}

    monkeypatch.setattr(server, "_gcode", gcode)
    monkeypatch.setattr(server, "_photo", photo)
    monkeypatch.setattr(server, "_query", query)
    monkeypatch.setattr(server, "_state", state)
    monkeypatch.setattr(server, "_format", lambda st: "status")
    monkeypatch.setattr(server, "_idle_state", idle())
    return sent


def test_plain_extrude_unchanged(printer):
    out = asyncio.run(server.extrude(50, 2))
    assert len(printer) == 1 and "G1 E50 F120" in printer[0]
    assert out == "extruded 50 mm at 2 mm/s, nozzle 245°C"


def test_photo_moves_to_centre_photographs_and_leaves_heater_on(printer):
    out = asyncio.run(server.extrude(50, 2, photo=True))
    assert printer[0] == "M109 S245"
    assert printer[1] == "G90\nG1 X127.5 Y129.5 F3000\nM400"
    assert "G1 E50 F120" in printer[2]
    assert printer[4:6] == ["PHOTO", "PHOTO"]
    # note: no wipe and no heater off: the strand stays for the user, the nozzle stays hot
    assert not any("BOX_NOZZLE_CLEAN" in c or c == "M104 S0" for c in printer)
    assert any("even thickness" in str(o) for o in out)


def test_photo_raise_bed_with_z_homed_raises_and_lowers(printer):
    asyncio.run(server.extrude(50, 2, photo=True, raise_bed=True))
    assert printer[0] == "G90\nG1 X127.5 Y129.5 F3000\nG1 Z30 F600\nM400"
    assert printer[-1] == "G90\nG1 Z128.0 F600\nM400"


def test_photo_raise_bed_refuses_hot_nozzle_without_z_home(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(homed="xy"))
    out = asyncio.run(server.extrude(50, 2, photo=True, raise_bed=True))
    assert "below 150" in out
    assert printer == []


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"mm": -5, "photo": True}, "positive mm"),
        ({"mm": 50, "raise_bed": True}, "only goes with photo"),
    ],
)
def test_bad_combinations_refused(printer, kwargs, why):
    out = asyncio.run(server.extrude(**kwargs))
    assert out.startswith("refused") and why in out
    assert printer == []


def test_heat_wait_sets_then_waits(monkeypatch, printer):
    waited = []

    async def fake_wait(until: str, timeout_min: float) -> str:
        waited.append((until, timeout_min))
        return "nozzle at 245°C"

    monkeypatch.setattr(server, "_wait_for", fake_wait)
    out = asyncio.run(server.heat(nozzle=245, wait=True, timeout_min=5))
    assert printer == ["M104 S245"]
    assert waited == [("hot", 5)]
    assert out == "set: M104 S245\nnozzle at 245°C"


def test_heat_wait_skipped_when_turning_off(monkeypatch, printer):
    async def fake_wait(*a):
        raise AssertionError("should not wait")

    monkeypatch.setattr(server, "_wait_for", fake_wait)
    out = asyncio.run(server.heat(nozzle=0, wait=True))
    assert out.startswith("set: M104 S0")


def test_heat_home_homes_cold_printer_then_heats(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(homed="", nozzle=20, target=0))
    out = asyncio.run(server.heat(nozzle=245, home=True))
    assert printer == ["G28", "M104 S245"]
    assert out.startswith("homed, then set: M104 S245")


def test_heat_home_xy_only_is_fine_hot(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(homed="z", nozzle=245))
    asyncio.run(server.heat(nozzle=245, home=True))
    assert printer == ["G28 X Y", "M104 S245"]


def test_heat_home_refuses_z_with_hot_nozzle(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(homed="xy", nozzle=200))
    out = asyncio.run(server.heat(nozzle=245, home=True))
    assert out.startswith("refused: Z isn't homed") and "home=True" in out
    assert printer == []


def test_heat_home_skips_when_homed(printer):
    out = asyncio.run(server.heat(nozzle=245, home=True))
    assert printer == ["M104 S245"] and out.startswith("set:")


def test_heat_hot_home_wipes_then_homes(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(homed="", nozzle=245))
    out = asyncio.run(server.heat(nozzle=245, home=True, hot_home=True))
    assert printer == ["G28 X Y", "BOX_GO_TO_EXTRUDE_POS\nBOX_NOZZLE_CLEAN", "G28 Z", "M104 S245"]
    assert out.startswith("wiped the nozzle and homed hot, then set:")


def test_heat_hot_home_still_homes_when_the_wipe_fails(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(homed="xy", nozzle=245))

    async def gcode(script: str, wait: float = 120) -> str:
        printer.append(script)
        if script.startswith("BOX_"):
            raise RuntimeError("no box")
        return "ok"

    monkeypatch.setattr(server, "_gcode", gcode)
    out = asyncio.run(server.heat(nozzle=245, home=True, hot_home=True))
    assert printer[-2:] == ["G28 Z", "M104 S245"]
    assert "the nozzle wipe failed" in out


def test_extrude_raise_bed_hot_home(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(homed="xy"))

    async def query(*objs):
        return {
            "filament_switch_sensor filament_sensor": {"filament_detected": True},
            "toolhead": {"position": [0, 0, 5, 0], "homed_axes": "xyz"},
        }

    monkeypatch.setattr(server, "_query", query)
    asyncio.run(server.extrude(50, 2, photo=True, raise_bed=True, hot_home=True))
    assert printer[:2] == ["BOX_GO_TO_EXTRUDE_POS\nBOX_NOZZLE_CLEAN", "G28 Z"]
    assert printer[2] == "G90\nG1 X127.5 Y129.5 F3000\nG1 Z30 F600\nM400"


def test_extrude_raise_bed_hot_refusal_mentions_hot_home(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(homed="xy"))
    out = asyncio.run(server.extrude(50, 2, photo=True, raise_bed=True))
    assert "hot_home=True" in out and "without raise_bed" in out
    assert printer == []


WIPE = "BOX_GO_TO_EXTRUDE_POS\nBOX_NOZZLE_CLEAN"


def test_hot_nozzle_is_wiped_and_left_alone(printer):
    out = asyncio.run(server.clean_nozzle())
    assert printer == [WIPE]
    assert out == "nozzle wiped at the purge spot"


def test_cold_nozzle_heats_wipes_and_turns_off(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(nozzle=30, target=0))
    out = asyncio.run(server.clean_nozzle(nozzle=245))
    assert printer == ["M109 S245", WIPE, "M104 S0"]
    assert "heater off again" in out


def test_cold_nozzle_without_a_temperature_is_refused(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(nozzle=30, target=0))
    out = asyncio.run(server.clean_nozzle())
    assert out.startswith("refused: the nozzle is 30°C, too cool to wipe; give nozzle=")
    assert printer == []
    assert asyncio.run(server.clean_nozzle(nozzle=120)).startswith("refused: nozzle must be 180")


def test_refused_unless_every_axis_is_homed(monkeypatch, printer):
    for homed in ("z", "xy"):
        monkeypatch.setattr(server, "_idle_state", idle(homed=homed))
        assert "every axis must be homed" in asyncio.run(server.clean_nozzle())
    assert printer == []


def test_heater_off_even_when_the_wipe_fails(monkeypatch, printer):
    monkeypatch.setattr(server, "_idle_state", idle(nozzle=30, target=0))

    async def gcode(script: str, wait: float = 120) -> str:
        printer.append(script)
        if script.startswith("BOX_"):
            raise RuntimeError("no box")
        return "ok"

    monkeypatch.setattr(server, "_gcode", gcode)
    out = asyncio.run(server.clean_nozzle(nozzle=245))
    assert out == "nozzle wipe failed (no box)"
    assert printer[-1] == "M104 S0"
