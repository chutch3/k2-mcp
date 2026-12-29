import asyncio

import httpx
import pytest

from k2_mcp import logs, printerconfig, server, status, watch
from k2_mcp.gcodecheck import check

WRAPPED = '{"code":"key1", "msg":"Shutdown due to webhooks request\nPrinter is shutdown'
TOKEN = "SECRETTOKEN123"

KLIPPY_LINES = [
    "[INFO] 2026-01-05 10:00:01,000 [root] [reactor:invoke:53] cmd: GET_BOX_STATE",
    "[ERROR] 2026-01-05 10:00:02,000 [root] [__init__:logging_callback:312] b'buf_len = 0x0'",
    "[WARNING] 2026-01-05 10:00:02,100 [root] [threading:run:910] Serial_485: got {'#msgid': 9}",
    "[ERROR] 2026-01-05 10:00:03,000 [root] [heaters:1] Heater extruder not heating at expected rate",
    (
        "[ERROR] 2026-01-05 10:00:05,648 [root] [klippy:invoke_shutdown:301] "
        "Transition to shutdown state: Shutdown due to webhooks request"
    ),
    'Received 640649.53: b\'{"id": 20751720, "method": "emergency_stop", "params": {}}\'',
]
KLIPPY = "\n".join(KLIPPY_LINES)
MOONRAKER = "\n".join(
    [
        (
            "2026-01-05 09:58:00,000 [websockets.py:_handle_identify()] - Websocket 1 Client Identified - "
            "Name: mainsail, Version: 2.0, Type: web"
        ),
        (
            f"2026-01-05 10:00:00,854 [app.py:log_request()] - 101 GET /websocket?token={TOKEN} (192.0.2.7) "
            "[_TRUSTED_USER_] 19.10ms"
        ),
        (
            "2026-01-05 10:00:00,862 [websockets.py:open()] - Websocket Opened: ID: 2, Proxied: False, "
            "User Agent: Mozilla/5.0 (Linux; Android 10; K) Chrome/159, Host Name: 192.0.2.1"
        ),
        (
            "2026-01-05 10:00:00,886 [websockets.py:_handle_identify()] - Websocket 2 Client Identified - "
            "Name: fluidd, Version: 1.30.0, Type: web"
        ),
        (
            f"2026-01-05 10:00:02,854 [app.py:log_request()] - 101 GET /websocket?token={TOKEN} (192.0.2.7) "
            "[_TRUSTED_USER_] 19.10ms"
        ),
        (
            "2026-01-05 10:00:02,862 [websockets.py:open()] - Websocket Opened: ID: 3, Proxied: False, "
            "User Agent: Mozilla/5.0 (Linux; Android 10; K) Chrome/159, Host Name: 192.0.2.1"
        ),
        (
            "2026-01-05 10:00:02,886 [websockets.py:_handle_identify()] - Websocket 3 Client Identified - "
            "Name: fluidd, Version: 1.30.0, Type: web"
        ),
        "2026-01-05 10:00:04,000 [app.py:log_request()] - 200 POST /printer/emergency_stop (192.0.2.9) 3ms",
    ]
)


def test_klipper_reason():
    assert logs.klipper_reason(WRAPPED) == "Shutdown due to webhooks request"
    assert (
        logs.klipper_reason("MCU 'mcu' shutdown: Timer too close\nmore")
        == "MCU 'mcu' shutdown: Timer too close"
    )
    assert logs.klipper_reason("") == ""


def test_last_shutdown_tells_the_story_without_tokens():
    out = logs.last_shutdown(KLIPPY, MOONRAKER)
    assert out is not None
    assert out.startswith("last shutdown: 2026-01-05 10:00:05 — Shutdown due to webhooks request")
    assert "asked for an emergency stop" in out
    assert "Heater extruder not heating" in out and "buf_len" not in out and "Serial_485" not in out
    assert "10:00:02 fluidd (web) from 192.0.2.7 on Android connected (2 times since 10:00:00)" in out
    assert "10:00:04 an HTTP emergency stop from 192.0.2.9" in out
    assert "mainsail" not in out  # note: connected more than a minute before
    assert TOKEN not in out


def test_no_shutdown():
    assert logs.last_shutdown("[INFO] 2026-01-05 10:00:01,000 all fine") is None


def _st(**over):
    s = {
        "extruder": {"temperature": 11, "target": 245, "pressure_advance": 0.04},
        "heater_bed": {"temperature": 12, "target": 70},
        "toolhead": {"position": [0, 0, 22.58, 0], "homed_axes": "xyz"},
        "virtual_sdcard": {"progress": 0.828},
        "box": {},
        "idle_timeout": {"state": "Idle"},
        "webhooks": {"state": "ready", "state_message": "Printer is ready"},
    }
    s.update(over)
    ps = {"state": "paused", "filename": "", "print_duration": 0, "total_duration": 0}
    return {"s": s, "ps": ps, "meta": {}, "cr": {}}


def test_format_puts_a_shutdown_first_and_shows_pa():
    out = server._format(_st(webhooks={"state": "shutdown", "state_message": WRAPPED}))
    first = out.splitlines()[0]
    assert first.startswith(
        "klipper: shutdown — Shutdown due to webhooks request; the state below is from before"
    )
    assert "| PA 0.04" in out


def test_format_says_when_a_screen_routine_runs():
    st = _st(idle_timeout={"state": "Printing"})
    st["ps"]["state"] = "standby"
    assert "busy: commands are running outside a print" in server._format(st)
    assert "busy:" not in server._format(_st())


def test_status_bar_shows_klipper_down():
    f = status.facts(_st(webhooks={"state": "shutdown", "state_message": WRAPPED}))
    assert status.line(f, plain=True) == "K2 klipper shutdown: Shutdown due to webhooks request"


def test_check_warns_when_the_slice_leaves_pressure_advance_to_the_printer(gcode):
    out = check(gcode(), live_pa=0.04)
    assert "slot A: pressure advance is off in this slice" in out and "(now 0.04)" in out
    assert "slot B: pressure advance" not in out  # note: slot B unused and enabled


class _R:
    def __init__(self, data=None, text="", headers=None):
        self.data, self.text, self.headers = data, text, headers or {}

    def json(self):
        return self.data


def _restart(monkeypatch, query, infos):
    calls = []

    async def q(*objs):
        return query

    async def req(method, path, **kw):
        calls.append((method, path))
        if path == "/printer/info":
            return _R({"result": infos.pop(0) if len(infos) > 1 else infos[0]})
        return _R({"result": "ok"})

    async def nap(_):
        return None

    async def state(*a, **kw):
        return _st()

    monkeypatch.setattr(server, "_query", q)
    monkeypatch.setattr(server, "_req", req)
    monkeypatch.setattr(server, "_state", state)
    monkeypatch.setattr(server.asyncio, "sleep", nap)
    return calls


def test_restart_refused_during_a_print(monkeypatch):
    calls = _restart(
        monkeypatch,
        {
            "webhooks": {"state": "ready"},
            "print_stats": {"state": "printing"},
            "idle_timeout": {"state": "Printing"},
        },
        [{"state": "ready"}],
    )
    assert asyncio.run(server.restart_firmware()).startswith("refused: a print is active")
    assert calls == []


def test_restart_refused_during_a_screen_routine(monkeypatch):
    calls = _restart(
        monkeypatch,
        {
            "webhooks": {"state": "ready"},
            "print_stats": {"state": "standby"},
            "idle_timeout": {"state": "Printing"},
        },
        [{"state": "ready"}],
    )
    assert asyncio.run(server.restart_firmware()) == server.BUSY and calls == []


def test_restart_after_a_shutdown_waits_for_ready(monkeypatch):
    # note: a shutdown keeps print_stats "paused", which must not block the restart
    calls = _restart(
        monkeypatch,
        {
            "webhooks": {"state": "shutdown"},
            "print_stats": {"state": "paused"},
            "idle_timeout": {"state": "Ready"},
        },
        [{"state": "shutdown"}, {"state": "startup"}, {"state": "ready"}],
    )
    out = asyncio.run(server.restart_firmware())
    assert out.startswith("Klipper restarted and is ready; heaters are off and no axis is homed")
    assert calls[0] == ("POST", "/printer/firmware_restart")


def test_restart_that_stays_shut_down_says_so(monkeypatch):
    _restart(
        monkeypatch,
        {
            "webhooks": {"state": "shutdown"},
            "print_stats": {"state": "standby"},
            "idle_timeout": {"state": "Ready"},
        },
        [{"state": "shutdown", "state_message": "MCU 'mcu' shutdown: Timer too close"}],
    )
    monkeypatch.setattr(server, "RESTART_SETTLE_S", 0)
    assert asyncio.run(server.restart_firmware()) == (
        "Klipper restarted but is shutdown: MCU 'mcu' shutdown: Timer too close; run diagnose"
    )


def test_shutdown_story_reads_back_until_it_finds_one(monkeypatch):
    older = KLIPPY + "\n"
    newer = "[INFO] 2026-01-05 10:05:00,000 restarted\n" * 3
    size = len(older) + len(newer)
    seen = []

    async def req(method, path, headers: dict, **kw):
        seen.append((path, headers["Range"]))
        if path == "/server/files/moonraker.log":
            return _R(text=MOONRAKER)
        lo, hi = (int(x) for x in headers["Range"].removeprefix("bytes=").split("-"))
        return _R(text=(older + newer)[lo : hi + 1])

    monkeypatch.setattr(server, "_req", req)
    monkeypatch.setattr(server, "LOG_CHUNK", len(newer))
    out = asyncio.run(server._shutdown_story(newer, size))
    assert "last shutdown: 2026-01-05 10:00:05" in out and "fluidd (web)" in out
    assert seen[0][0] == "/server/files/klippy.log"


def test_shutdown_story_gives_up_after_the_cap(monkeypatch):
    async def req(method, path, headers: dict, **kw):
        return _R(text="[INFO] 2026-01-05 10:05:00,000 fine\n")

    monkeypatch.setattr(server, "_req", req)
    monkeypatch.setattr(server, "LOG_CHUNK", 10)
    assert asyncio.run(server._shutdown_story("x", 1000)).startswith("last shutdown: none in the last")


@pytest.mark.parametrize(
    "handler, expected",
    [
        (
            lambda r: httpx.Response(200, json={"result": {"state_message": WRAPPED}}),
            "shutdown: Shutdown due to webhooks request (diagnose says more)",
        ),
        (lambda r: httpx.Response(500), "shutdown"),
    ],
)
def test_watch_alert_says_why(monkeypatch, handler, expected):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(watch, "HTTP", "http://printer.example:7125")
    assert asyncio.run(watch.klipper_why("shutdown")) == expected


CONFIG = {
    "extruder": {"max_temp": 350.0, "pressure_advance": 0.04, "nozzle_diameter": 0.4},
    "heater_bed": {"max_temp": 115.0},
    "idle_timeout": {"timeout": 99999999.0, "gcode": "\nTURN_OFF_HEATERS\nM84\n"},
    "temperature_fan chamber_fan": {"max_temp": 70.0},
    "temperature_sensor chamber_temp": {"sensor_type": "EPCOS 100K B57560G104F"},
    "gcode_macro load_material": {"gcode": "G28\n" * 200},
    "gcode_macro quit_material": {"gcode": "M104 S0"},
    "webhooks extra": {"api_key": "abc123", "password": "hunter2"},
}


def test_printer_config_overview_groups_kinds():
    out = printerconfig.describe(CONFIG)
    assert out.splitlines()[0] == "8 sections"
    assert "  extruder, heater_bed, idle_timeout" in out
    assert "  gcode_macro (2): load_material, quit_material" in out
    assert "  temperature_fan (1): chamber_fan" in out


def test_printer_config_section_key_and_partial_names():
    assert (
        printerconfig.describe(CONFIG, "idle_timeout", "timeout") == "[idle_timeout]\n  timeout: 99999999.0"
    )
    out = printerconfig.describe(CONFIG, "chamber")
    assert "[temperature_fan chamber_fan]" in out and "[temperature_sensor chamber_temp]" in out
    assert printerconfig.describe(CONFIG, "Heater_Bed", "max") == "[heater_bed]\n  max_temp: 115.0"
    assert "has no setting matching 'nope'" in printerconfig.describe(CONFIG, "extruder", "nope")
    assert printerconfig.describe(CONFIG, "extrudr").startswith(
        "no section matching 'extrudr'; close: extruder"
    )


def test_printer_config_cuts_long_values_and_hides_secrets():
    out = printerconfig.describe(CONFIG, "load_material")
    assert "(799 characters; full=True for all)" in out
    assert "(characters" not in printerconfig.describe(CONFIG, "load_material", full=True)
    hidden = printerconfig.describe(CONFIG, "webhooks extra")
    assert "abc123" not in hidden and "hunter2" not in hidden and hidden.count("(hidden)") == 2


def test_printer_config_tool_reads_configfile(monkeypatch):
    seen = {}

    async def req(method, path, **kw):
        seen.update(kw.get("params", {}))
        return _R({"result": {"status": {"configfile": {"settings": CONFIG}}}})

    monkeypatch.setattr(server, "_req", req)
    assert asyncio.run(server.printer_config("heater_bed")) == "[heater_bed]\n  max_temp: 115.0"
    assert seen == {"configfile": "settings"}
