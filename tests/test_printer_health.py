import asyncio

import pytest

from k2_mcp import health, logs, server


def test_host_line_and_low_memory_warning():
    ok = {"system_memory": {"total": 499948, "available": 318988}, "system_uptime": 3600 * 2}
    assert health.host_line(ok) == "printer computer: 311/488 MB free, up 2.0 h"
    low = {"system_memory": {"total": 499948, "available": 49504}, "system_uptime": 3600 * 188}
    out = health.host_line(low)
    assert out is not None and out.startswith("printer computer: 48/488 MB free, up 188.0 h — memory is low")
    assert health.host_line({}) is None


def test_sensor_text():
    assert server._sensor_text({"filament_detected": True}) == " | filament at toolhead"
    assert server._sensor_text({"filament_detected": False}) == " | no filament at toolhead"
    assert server._sensor_text(None) == ""


@pytest.mark.parametrize(
    "script", ["SET_KINEMATIC_POSITION Z=0", "G91\nforce_move STEPPER=stepper_y DISTANCE=10 VELOCITY=5"]
)
def test_gcode_refuses_made_up_positions(monkeypatch, script):
    sent = []

    async def gcode(s, wait=120):
        sent.append(s)
        return "ok"

    monkeypatch.setattr(server, "_gcode", gcode)
    out = asyncio.run(server.gcode(script))
    assert out.startswith("refused:") and "hasn't measured" in out and sent == []


def test_wait_for_layer_needs_a_layer():
    assert asyncio.run(server.wait("layer")).startswith("refused: until='layer' needs layer=N")


def test_wait_for_layer_reads_the_k2_layer_count(monkeypatch):
    # note: the K2 leaves print_stats.info.current_layer empty; only Creality's status has the layer.
    async def state(cr_age=None):
        ps = {
            "state": "printing",
            "filename": "x.gcode",
            "info": {"current_layer": None, "total_layer": None},
        }
        return {"ps": ps, "s": {}}

    async def cr(max_age=0):
        return {"layer": 61, "TotalLayer": 158}

    monkeypatch.setattr(server, "_state", state)
    monkeypatch.setattr(server, "_cr", cr)
    monkeypatch.setattr(server, "_format", lambda st: "status")
    out = asyncio.run(server.wait("layer", layer=60, timeout_min=1))
    assert out.startswith("layer 61 reached")


def _log(level: str, t: str, text: str) -> str:
    return f"[{level}] 2026-12-29 {t} [root] [x] {text}"


SHUTDOWN = (
    'Transition to shutdown state: {"code":"key564","msg":"Heater extruder not heating at expected rate"}'
)
KLIPPY = "\n".join(
    [
        _log("INFO", "19:05:41,100", "Stats 1: extruder: target=245 temp=244.4 pwm=0.412"),
        _log("INFO", "19:05:46,197", "mcu 'nozzle_mcu': #output: Timer too close"),
        _log("INFO", "19:05:49,075", "MCU 'nozzle_mcu' shutdown: Stepper too far in past"),
        _log("INFO", "19:05:51,324", "Resetting prediction variance"),
        _log("INFO", "19:06:08,446", "webhooks: socket write error"),
        _log("ERROR", "19:06:09,382", "Heater extruder not heating at expected rate"),
        _log("ERROR", "19:06:09,528", SHUTDOWN),
    ]
)
MOONRAKER = (
    "2026-12-29 19:06:12,780 [proc_stats.py:_watchdog_callback()] - EVENT LOOP BLOCKED: 28.81 seconds\n"
)


def test_shutdown_story_finds_a_frozen_printer_behind_a_heater_error():
    out = logs.last_shutdown(KLIPPY, MOONRAKER)
    assert out is not None
    assert "MCU 'nozzle_mcu' shutdown: Stepper too far in past" in out
    assert "last nozzle reading: 244.4/245°C at 19:05:41" in out
    assert "klippy.log went silent for 17 s (19:05:51–19:06:08)" in out
    assert "event loop was blocked for 29 s" in out
    assert "cause: the printer's own computer stalled" in out


def test_shutdown_story_without_a_freeze_names_no_stall():
    plain = _log("ERROR", "19:06:08,000", "something else") + "\n" + _log("ERROR", "19:06:09,528", SHUTDOWN)
    out = logs.last_shutdown(plain)
    assert out is not None and "stalled" not in out and "silent" not in out
