import asyncio

import pytest

from k2_mcp import server


def idle(z: float, homed: str = "xyz", state: str = "complete", later: str | None = None):
    """Fake _idle_state; `later` is the print state seen on every check after the first."""
    calls = []

    async def fake() -> tuple[dict, str | None]:
        calls.append(1)
        now = state if len(calls) == 1 or later is None else later
        st = {
            "ps": {"state": now, "filename": "part.gcode"},
            "s": {"toolhead": {"position": [0, 0, z, 0], "homed_axes": homed}},
        }
        return st, None

    return fake


def height(h: float | str):
    async def fake(st: dict) -> tuple[float, str] | str:
        return h if isinstance(h, str) else (h, "part.gcode")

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

    async def query(*objs):
        return {"gcode_move": {"absolute_coordinates": True}}

    monkeypatch.setattr(server, "_gcode", gcode)
    monkeypatch.setattr(server, "_photo", photo)
    monkeypatch.setattr(server, "_query", query)
    return sent


def test_raises_to_part_height_plus_margin_and_back(monkeypatch, moves):
    monkeypatch.setattr(server, "_idle_state", idle(128))
    monkeypatch.setattr(server, "_part_height", height(50.6))
    asyncio.run(server.snapshot(inspect=True))
    assert moves == ["G90\nG1 Z65.6 F600\nM400", "PHOTO", "G90\nG1 Z128.0 F600\nM400"]


def test_short_part_still_stops_at_the_minimum_distance(monkeypatch, moves):
    monkeypatch.setattr(server, "_idle_state", idle(200))
    monkeypatch.setattr(server, "_part_height", height(6.4))
    asyncio.run(server.snapshot(inspect=True))
    assert moves[0] == "G90\nG1 Z50.0 F600\nM400"


@pytest.mark.parametrize(
    ("z", "h", "homed", "state", "why"),
    [
        (128, "there is no print in the history", "xyz", "complete", "no print in the history"),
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
    assert moves[-1] == "G90\nG1 Z128.0 F600\nM400"


def test_moves_back_when_the_call_is_cancelled(monkeypatch, moves):
    async def slow(*a):
        await asyncio.sleep(10)

    monkeypatch.setattr(server, "_idle_state", idle(128))
    monkeypatch.setattr(server, "_part_height", height(50.6))
    monkeypatch.setattr(server, "_photo", slow)

    async def go():
        t = asyncio.create_task(server.snapshot(inspect=True))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(go())
    assert moves[-1] == "G90\nG1 Z128.0 F600\nM400"


def test_does_not_move_back_into_a_print_that_started(monkeypatch, moves):
    monkeypatch.setattr(server, "_idle_state", idle(128, later="printing"))
    monkeypatch.setattr(server, "_part_height", height(50.6))
    out = asyncio.run(server.snapshot(inspect=True))
    assert moves == ["G90\nG1 Z65.6 F600\nM400", "PHOTO"]
    assert isinstance(out, str) and "a print started" in out


def test_restores_relative_positioning(monkeypatch, moves):
    async def query(*objs):
        return {"gcode_move": {"absolute_coordinates": False}}

    monkeypatch.setattr(server, "_query", query)
    monkeypatch.setattr(server, "_idle_state", idle(128))
    monkeypatch.setattr(server, "_part_height", height(50.6))
    asyncio.run(server.snapshot(inspect=True))
    assert moves[-1].endswith("\nG91")


class _Resp:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def _history(monkeypatch, job, now_meta, header):
    async def req(method, path, **kw):
        return _Resp({"result": {"jobs": [job] if job else []}})

    async def metadata(name):
        return now_meta

    async def head(name):
        return header

    monkeypatch.setattr(server, "_req", req)
    monkeypatch.setattr(server, "_metadata", metadata)
    monkeypatch.setattr(server, "_header_height", head)


JOB = {
    "filename": "part.gcode",
    "status": "completed",
    "metadata": {"object_height": 130.2, "modified": 100.0},
}
ST = {"ps": {"filename": "part.gcode"}}


def test_height_is_the_largest_of_agreeing_figures(monkeypatch):
    _history(monkeypatch, JOB, {"object_height": 130.2, "modified": 100.0}, 130.6)
    assert asyncio.run(server._part_height(ST)) == (130.6, "part.gcode")


@pytest.mark.parametrize(
    ("job", "now", "header", "why"),
    [
        # note: a vase whose Moonraker guess is the start G-code's Z0.2
        (
            JOB | {"metadata": {"object_height": 0.2, "modified": 100.0}},
            {"modified": 100.0},
            204.0,
            "disagree",
        ),
        (JOB, {"object_height": 130.2, "modified": 200.0}, 130.6, "replaced after it printed"),
        (JOB, {"object_height": 130.2, "modified": 100.0}, None, "no '; max_z_height:'"),
        (JOB | {"status": "in_progress"}, {"modified": 100.0}, 130.6, "is in_progress"),
        (JOB | {"filename": "other.gcode"}, {"modified": 100.0}, 130.6, "last print in the history is other"),
        (None, {}, 130.6, "no print in the history"),
        (JOB, {}, 130.6, "no longer on the printer"),
        (JOB | {"metadata": {"modified": 100.0}}, {"modified": 100.0}, 0.4, "can't be right"),
    ],
)
def test_height_refusals(monkeypatch, job, now, header, why):
    _history(monkeypatch, job, now, header)
    out = asyncio.run(server._part_height(ST))
    assert isinstance(out, str) and why in out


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
