import asyncio
import os

import pytest

from k2_mcp import dry, server, status
from k2_mcp.dry import ADJUST_S, BED_MAX, BED_MIN, Dryer, plan

H = 3600


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(dry, "STATE_DIR", tmp_path)
    monkeypatch.setattr(dry, "STATE", tmp_path / "dry.json")
    monkeypatch.setattr(server, "DRY_LOG", tmp_path / "dry.log")


def _refused(out: tuple[float, float] | str, why: str) -> bool:
    return isinstance(out, str) and out.startswith(why)


def test_plan_finds_materials_and_variants():
    assert plan("PETG-CF") == (65, 8)
    assert plan("Fiberon PETG-rCF08") == (65, 8)
    assert plan("Elegoo PLA+") == (45, 6)
    assert plan("PA12-CF") == (70, 8)
    assert plan("wood", temp=50) == (50, 6)
    assert plan("PETG", hours=3) == (65, 3)
    assert _refused(plan("wood"), "refused: no drying temperature known for 'wood'")
    assert _refused(plan("PLA", temp=90), "refused: drying temperature must be 40–70°C")
    assert _refused(plan("PLA", hours=0), "refused: hours")


def _s(bed=90.0, target=90.0, state="standby", idle="Ready", homed="xy", klipper="ready"):
    return {
        "heater_bed": {"temperature": bed, "target": target},
        "print_stats": {"state": state},
        "idle_timeout": {"state": idle},
        "toolhead": {"homed_axes": homed},
        "webhooks": {
            "state": klipper,
            "state_message": '{"code":"key1", "msg":"Shutdown due to webhooks request',
        },
    }


def _d(**kw):
    return Dryer(temp=65, start=0, end=8 * H, bed=90, **kw)


def test_bed_follows_the_chamber():
    d = _d()
    assert d.step(_s(), 50, ADJUST_S)[0] == 95  # note: cold chamber, bed up
    assert d.step(_s(target=95), 50, ADJUST_S + 60)[0] is None  # note: waits ADJUST_S between moves
    assert d.step(_s(target=95), 70, 2 * ADJUST_S)[0] == 90  # note: too warm, bed down
    assert d.step(_s(target=90), 65, 3 * ADJUST_S)[0] is None  # note: on target


def test_bed_stays_within_limits_and_says_when_the_chamber_cant_get_there():
    d = _d()
    d.bed = BED_MAX
    new, alerts, _ = d.step(_s(target=BED_MAX), 50, 2 * H)
    assert new is None and any(a[0] == "chamber not reaching temperature" for a in alerts)
    d2 = _d()
    d2.bed = BED_MIN
    assert d2.step(_s(target=BED_MIN), 68, ADJUST_S)[0] is None


def test_overheat_turns_the_bed_down_and_alerts_once():
    d = _d()
    new, alerts, why = d.step(_s(), 75, 60)
    assert new == BED_MIN and alerts[0][:2] == ("chamber too hot", 5) and why is None
    assert d.step(_s(target=BED_MIN), 75, 120)[1] == []


def test_a_print_or_homing_hands_over_without_touching_the_heaters():
    d = _d()
    assert d.step(_s(idle="Printing"), 60, 60)[2] is None  # note: one busy poll may be our own command
    _, alerts, why = d.step(_s(idle="Printing"), 60, 120)
    assert why.startswith("handover") and alerts[0][1] == 5
    _, _, why = _d().step(_s(homed="xyz"), 60, 60)
    assert why.startswith("handover")
    _, _, why = _d(homed_z=True).step(_s(homed="xyz"), 60, 60)
    assert why is None  # note: Z was already homed when the dry started


def test_bed_changed_elsewhere():
    assert _d().step(_s(target=0), 60, 60)[2] == "stopped: the bed was turned off"
    assert _d().step(_s(target=60), 60, 60)[2] == "handover: the bed target changed"


def test_klipper_stop_bed_low_flip_and_end():
    _, alerts, why = _d().step(_s(klipper="shutdown"), 60, 60)
    assert why.startswith("failed") and "Shutdown due to webhooks request" in alerts[0][2]
    d = _d()
    d.step(_s(bed=60), 64, 31 * 60)
    _, alerts, _ = d.step(_s(bed=60), 64, 37 * 60)
    assert alerts[0][:2] == ("bed not holding temperature", 4)
    _, alerts, _ = _d().step(_s(), 65, 4 * H)
    assert alerts[-1][0] == "halfway"
    assert _d().step(_s(), 65, 8 * H)[2] == "done"


def test_summary_and_status_lines(monkeypatch):
    st = {
        "pid": os.getpid(),
        "material": "PETG-CF",
        "temp": 65,
        "start": 0,
        "end": 5 * H + 12 * 60,
        "bed": 95,
        "chamber": 63.2,
    }
    assert dry.summary(st, now=0) == "drying PETG-CF: chamber 63/65°C, bed 95°C, 5h12m left"
    dry.write_state(st)
    assert oct(dry.STATE.stat().st_mode & 0o777) == "0o600"
    assert dry.running() is None  # note: this test's process isn't a dry
    monkeypatch.setattr(dry, "running", lambda: st)
    f = status.facts(
        {
            "s": {"extruder": {"temperature": 20}, "heater_bed": {"temperature": 95}},
            "ps": {"state": "standby"},
            "meta": {},
        }
    )
    assert status.line(f, plain=True).startswith("K2 drying PETG-CF: chamber 63/65°C")


class _Printer:
    def __init__(self, polls):
        self.polls, self.sent = list(polls), []

    async def query(self, *objs):
        if objs == ("print_stats",):
            return {"print_stats": {"state": "standby"}}
        s = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        return {**s, "temperature_sensor chamber_temp": {"temperature": 64}}

    async def gcode(self, script, wait=120):
        self.sent.append(script)
        return "ok"


def _fake(monkeypatch, polls, end_after=0.0):
    p = _Printer(polls)

    async def sections():
        return "temperature_sensor chamber_temp", "temperature_fan chamber_fan", 35.0

    monkeypatch.setattr(server, "_query", p.query)
    monkeypatch.setattr(server, "_gcode", p.gcode)
    monkeypatch.setattr(dry, "_sections", sections)
    monkeypatch.setattr(dry, "POLL_S", 0)
    monkeypatch.setattr(dry.Ntfy, "from_env", classmethod(lambda cls, url: None))
    return p


def test_run_sets_up_holds_and_tidies_up(monkeypatch):
    p = _fake(monkeypatch, [_s()])
    assert asyncio.run(dry.run(65, 0.0003, "PETG-CF")) == 0
    assert p.sent[:2] == ["SET_TEMPERATURE_FAN_TARGET TEMPERATURE_FAN=chamber_fan TARGET=68", "M140 S90"]
    assert p.sent[-2:] == ["M140 S0", "SET_TEMPERATURE_FAN_TARGET TEMPERATURE_FAN=chamber_fan TARGET=35"]
    assert not dry.STATE.exists()


def test_run_leaves_the_bed_to_a_print_that_took_over(monkeypatch):
    p = _fake(monkeypatch, [_s(state="printing")])
    assert asyncio.run(dry.run(65, 1, "PETG")) == 1
    assert "M140 S0" not in p.sent and p.sent[-1].endswith("TARGET=35")


def test_off_tidies_up_after_a_dead_process_and_the_backup_leaves_a_live_one(monkeypatch):
    p = _fake(monkeypatch, [_s()])
    dry.write_state({"pid": 999999999, "fan": "temperature_fan chamber_fan", "fan_target": 35.0})
    assert asyncio.run(dry.off()).startswith("the dry's process had ended; tidied up: bed off")
    assert p.sent == ["M140 S0", "SET_TEMPERATURE_FAN_TARGET TEMPERATURE_FAN=chamber_fan TARGET=35"]
    assert asyncio.run(dry.off()) == "no dry running"
    monkeypatch.setattr(dry, "running", lambda: {"pid": 1})
    assert asyncio.run(dry.off(stale=True)) == "a dry is running; the backup timer leaves it alone"


def test_tool_refusals(monkeypatch):
    assert asyncio.run(server.dry("start", "PETG-CF")).startswith("refused: ask the user to lay the spool")
    assert asyncio.run(server.dry("start", "wood", spool_on_bed=True)).startswith("refused: no drying")

    async def q(*objs):
        return {"webhooks": {"state": "ready"}, "print_stats": {"state": "printing"}, "idle_timeout": {}}

    monkeypatch.setattr(server, "_query", q)
    assert asyncio.run(server.dry("start", "PETG-CF", spool_on_bed=True)) == "refused: a print is active"
    assert asyncio.run(server.dry("status")) == "no dry running"
    assert asyncio.run(server.dry("bake")).startswith("refused: action must be")


def test_tool_starts_the_background_dry(monkeypatch):
    async def q(*objs):
        return {
            "webhooks": {"state": "ready"},
            "print_stats": {"state": "standby"},
            "idle_timeout": {"state": "Idle"},
        }

    started = {}

    class Proc:
        returncode = None

        def poll(self):
            return None

    def popen(cmd, **kw):
        started["cmd"] = cmd
        return Proc()

    async def nap(_):
        return None

    monkeypatch.setattr(server, "_query", q)
    monkeypatch.setattr(server.subprocess, "Popen", popen)
    monkeypatch.setattr(server, "_dry_backup", lambda hours: "a backup timer turns the bed off")
    monkeypatch.setattr(server.asyncio, "sleep", nap)
    out = asyncio.run(server.dry("start", "PETG-CF", spool_on_bed=True, keep_awake=False))
    assert started["cmd"][1:] == [
        "-m",
        "k2_mcp.dry",
        "run",
        "--temp",
        "65",
        "--hours",
        "8",
        "--material",
        "PETG-CF",
    ]
    assert out.startswith("drying at 65°C for 8 h") and "nothing may home Z" in out
