import asyncio

import pytest

from k2_mcp import server


def idle(z: float, homed: str = "xyz", state: str = "complete"):
    async def fake() -> tuple[dict, str | None]:
        st = {
            "ps": {"state": state, "filename": "part.gcode"},
            "s": {"toolhead": {"position": [0, 0, z, 0], "homed_axes": homed}},
        }
        return st, None

    return fake


def height(h: float | None):
    async def fake(st: dict) -> tuple[float | None, str]:
        return h, "part.gcode"

    return fake


@pytest.fixture
def moves(monkeypatch):
    sent: list[str] = []

    async def gcode(script: str, wait: float = 120) -> str:
        sent.append(script)
        return "ok"

    async def photo(*a) -> str:
        sent.append("PHOTO")
        return "frame"

    monkeypatch.setattr(server, "_gcode", gcode)
    monkeypatch.setattr(server, "_photo", photo)
    return sent


def test_raises_to_part_height_plus_margin_and_back(monkeypatch, moves):
    monkeypatch.setattr(server, "_idle_state", idle(128))
    monkeypatch.setattr(server, "_part_height", height(50.6))
    asyncio.run(server.snapshot(inspect=True))
    assert moves == ["G90\nG1 Z65.6 F600\nM400", "PHOTO", "G90\nG1 Z128.0 F600"]


def test_short_part_still_stops_at_the_minimum_distance(monkeypatch, moves):
    monkeypatch.setattr(server, "_idle_state", idle(200))
    monkeypatch.setattr(server, "_part_height", height(6.4))
    asyncio.run(server.snapshot(inspect=True))
    assert moves[0] == "G90\nG1 Z50.0 F600\nM400"


@pytest.mark.parametrize(
    ("z", "h", "homed", "state", "why"),
    [
        (128, None, "xyz", "complete", "can't tell how tall"),
        (128, 120, "xyz", "complete", "isn't safe"),
        (128, 50, "xy", "complete", "Z isn't homed"),
        (128, 50, "xyz", "printing", "a print is active"),
    ],
)
def test_refuses_without_moving(monkeypatch, moves, z, h, homed, state, why):
    monkeypatch.setattr(server, "_idle_state", idle(z, homed, state))
    monkeypatch.setattr(server, "_part_height", height(h))
    out = asyncio.run(server.snapshot(inspect=True))
    assert isinstance(out, str) and out.startswith("refused") and why in out
    assert moves == []


def test_moves_back_even_if_the_photo_fails(monkeypatch, moves):
    async def broken(*a):
        raise RuntimeError("camera gone")

    monkeypatch.setattr(server, "_idle_state", idle(128))
    monkeypatch.setattr(server, "_part_height", height(50.6))
    monkeypatch.setattr(server, "_photo", broken)
    with pytest.raises(RuntimeError):
        asyncio.run(server.snapshot(inspect=True))
    assert moves[-1] == "G90\nG1 Z128.0 F600"


def test_creality_status_is_reused_briefly(monkeypatch):
    calls = []

    async def creality(host, request=None, listen=3.0):
        calls.append(1)
        return {"lightSw": 1}

    monkeypatch.setattr(server, "creality", creality)
    monkeypatch.setattr(server, "_cr_cache", None)
    asyncio.run(server._cr())
    asyncio.run(server._cr())
    assert len(calls) == 1
    asyncio.run(server._cr(max_age=0))
    assert len(calls) == 2
