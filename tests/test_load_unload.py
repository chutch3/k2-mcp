import asyncio

import pytest

from k2_mcp import server

BOX = {
    "state": "connect",
    "same_material": [
        ["000014", "09ea7ae", ["T1A"], "PETG-CF"],
        ["000001", "0f4e076", ["T1B"], "PLA"],
    ],
    "T1": {"filament": "A", "material_type": ["000014", "000001", "-1", "-1"]},
}


def idle(state: str = "standby", refusal: str | None = None):
    async def fake() -> tuple[dict, str | None]:
        return {"ps": {"state": state}, "s": {}}, refusal

    return fake


@pytest.fixture
def printer(monkeypatch):
    sent: list[str] = []
    # note: what the printer reports before and after the command runs
    seen: dict = {"box": BOX, "after_box": BOX, "sensor": True, "after_sensor": True, "result": "ok"}

    async def gcode(script: str, wait: float = 120) -> str | None:
        sent.append(script)
        if isinstance(seen["result"], Exception):
            raise seen["result"]
        seen["box"], seen["sensor"] = seen["after_box"], seen["after_sensor"]
        return seen["result"]

    async def query(*objs):
        return {
            "box": seen["box"],
            "filament_switch_sensor filament_sensor": {"filament_detected": seen["sensor"]},
        }

    async def state(*a, **kw):
        return {}

    monkeypatch.setattr(server, "_gcode", gcode)
    monkeypatch.setattr(server, "_query", query)
    monkeypatch.setattr(server, "_state", state)
    monkeypatch.setattr(server, "_format", lambda st: "status")
    monkeypatch.setattr(server, "_idle_state", idle())
    return sent, seen


@pytest.mark.parametrize(("slot", "tnn"), [("A", "T1A"), ("b", "T1B"), ("2C", "T2C"), ("T3D", "T3D")])
def test_slot_names(slot, tnn):
    assert server._tnn(slot) == tnn


@pytest.mark.parametrize("slot", ["", "E", "5A", "T1", "AA"])
def test_bad_slot_names(slot):
    assert server._tnn(slot) is None


def test_load_runs_the_screens_steps_with_the_slot(printer):
    sent, seen = printer
    seen["sensor"] = False
    out = asyncio.run(server.load("B"))
    steps = sent[0].splitlines()
    assert steps[0] == "BOX_LOAD_MATERIAL_HEATING"
    assert "BOX_LOAD_MATERIAL_EXTRUDE_MATERIAL TNN=T1B" in steps
    assert "BOX_LOAD_MATERIAL_MATERIAL_FLUSH TNN=T1B" in steps
    assert steps[-1] == "BOX_LOAD_MATERIAL_END"
    # note: CFS still says A here because the fake box doesn't change; that is reported
    assert "reports slot A loaded, not B" in out


def test_load_reports_success_when_the_cfs_and_sensor_agree(printer):
    _, seen = printer
    seen["after_box"] = {**BOX, "T1": {"filament": "B", "material_type": ["000014", "000001", "-1", "-1"]}}
    out = asyncio.run(server.load("B"))
    assert out.startswith("loaded T1B (PLA)")


@pytest.mark.parametrize(
    ("slot", "why"),
    [("C", "no filament in T1C"), ("Z", "isn't a CFS slot")],
)
def test_load_refuses_empty_or_bad_slots(printer, slot, why):
    sent, _ = printer
    out = asyncio.run(server.load(slot))
    assert out.startswith("refused") and why in out
    assert sent == []


@pytest.mark.parametrize(
    ("fake", "why"),
    [(idle(state="printing"), "a print is active"), (idle(refusal="refused: busy"), "busy")],
)
def test_load_and_unload_refuse_while_busy(monkeypatch, printer, fake, why):
    sent, _ = printer
    monkeypatch.setattr(server, "_idle_state", fake)
    assert why in asyncio.run(server.load("A"))
    assert why in asyncio.run(server.unload())
    assert sent == []


def test_load_refuses_when_the_cfs_is_disconnected(printer):
    sent, seen = printer
    seen["box"] = {**BOX, "state": "disconnect"}
    assert "isn't connected" in asyncio.run(server.load("A"))
    assert sent == []


def test_load_failure_and_timeout_are_reported(printer):
    _, seen = printer
    seen["result"] = RuntimeError("printer refused: extrude timeout")
    assert "load of T1A failed: printer refused: extrude timeout" in asyncio.run(server.load("A"))
    seen["result"] = None
    assert "still running" in asyncio.run(server.load("A"))


def test_load_notices_no_filament_at_the_toolhead_afterwards(printer):
    _, seen = printer
    seen["after_sensor"] = False
    assert "sees no filament" in asyncio.run(server.load("A"))


def test_unload(printer):
    sent, seen = printer
    seen["after_sensor"] = False
    out = asyncio.run(server.unload())
    assert sent == ["BOX_QUIT_MATERIAL"]
    assert out.startswith("unloaded the toolhead")


def test_unload_with_nothing_loaded(printer):
    sent, seen = printer
    seen["sensor"] = False
    assert "nothing to unload" in asyncio.run(server.unload())
    assert sent == []


def test_unload_notices_filament_still_there(printer):
    assert "still sees filament" in asyncio.run(server.unload())
