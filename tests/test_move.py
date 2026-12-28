import asyncio

import pytest

from k2_mcp import server


def idle(homed: str = "xyz", state: str = "standby"):
    """Fake _idle_state; reports every axis homed once G28 has been sent."""
    sent: list[str] = []

    async def fake() -> tuple[dict, str | None]:
        axes = "xyz" if any(c.startswith("G28") for c in sent) else homed
        th = {
            "position": [10, 20, 30, 0],
            "homed_axes": axes,
            "axis_minimum": [0, 0, 0, 0],
            "axis_maximum": [260, 260, 260, 0],
        }
        return {"ps": {"state": state}, "s": {"toolhead": th}}, None

    return fake, sent


@pytest.fixture
def printer(monkeypatch):
    def setup(homed: str = "xyz", state: str = "standby") -> list[str]:
        fake, sent = idle(homed, state)

        async def gcode(script: str, wait: float = 120) -> str:
            sent.append(script)
            return "ok"

        monkeypatch.setattr(server, "_idle_state", fake)
        monkeypatch.setattr(server, "_gcode", gcode)
        return sent

    return setup


def test_move_refuses_unhomed_without_home(printer):
    sent = printer(homed="")
    out = asyncio.run(server.move("center"))
    assert out.startswith("refused: X and Y not homed") and "home=True" in out
    assert sent == []


def test_move_homes_then_moves(printer):
    sent = printer(homed="")
    out = asyncio.run(server.move("center", home=True))
    assert sent[0] == "G28 X Y"
    assert sent[1] == "G90\nG1 X130.0 Y130.0 F3000\nM400"
    assert out == "homed, then toolhead at X130.0 Y130.0"


def test_move_skips_homing_when_already_homed(printer):
    sent = printer()
    out = asyncio.run(server.move("center", home=True))
    assert not any(c.startswith("G28") for c in sent)
    assert out == "toolhead at X130.0 Y130.0"


def test_move_bad_spot_refused_before_homing(printer):
    sent = printer(homed="")
    out = asyncio.run(server.move("middle", home=True))
    assert out.startswith("refused: unknown spot")
    assert sent == []


def test_move_bed_refuses_unhomed_without_home(printer):
    sent = printer(homed="xy")
    out = asyncio.run(server.move_bed(100))
    assert out.startswith("refused: Z not homed") and "home=True" in out
    assert sent == []


def test_move_bed_homes_all_then_moves(printer):
    sent = printer(homed="xy")
    out = asyncio.run(server.move_bed(100, home=True))
    assert sent == ["G28", "G90\nG1 Z100 F600"]
    assert out == "homed, then moved bed to Z100"


def test_move_bed_out_of_range_refused_before_homing(printer):
    sent = printer(homed="")
    out = asyncio.run(server.move_bed(300, home=True))
    assert out.startswith("refused: z must be")
    assert sent == []
