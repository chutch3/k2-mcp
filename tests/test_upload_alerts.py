import asyncio

from k2_mcp import server


class _Resp:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def _fake_upload(started):
    async def req(*a, **kw):
        return _Resp({"item": {"path": "x.gcode"}, "print_started": started})

    return req


def test_upload_without_a_started_print_does_not_turn_alerts_on(gcode, monkeypatch):
    called = []

    async def on(*a, **kw):
        called.append(1)
        return "alerts on"

    monkeypatch.setattr(server, "_alerts_on", on)
    monkeypatch.setattr(server, "_req", _fake_upload(False))
    out = asyncio.run(server.upload(str(gcode()), start=True, alerts=True))
    assert "alerts not turned on: the printer didn't start the print" in out and not called
    out = asyncio.run(server.upload(str(gcode()), start=False, alerts=True))
    assert "start=False" in out and not called
    monkeypatch.setattr(server, "_req", _fake_upload(True))
    assert "alerts on" in asyncio.run(server.upload(str(gcode()), start=True, alerts=True))
