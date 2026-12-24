import argparse
import asyncio

from k2_mcp import watch
from k2_mcp.notify import classify


def watcher(meta: dict) -> watch.Watcher:
    args = argparse.Namespace(until="done", progress=0, soak=15)
    w = watch.Watcher(args)
    w.file, w.meta = "part.gcode", meta
    w.s = {"print_stats": {"state": "printing", "filename": "part.gcode"}}
    w.state = "printing"
    return w


def sensor(w: watch.Watcher, pos: int, progress: float, detected: bool) -> None:
    diff = {
        "virtual_sdcard": {"file_position": pos, "progress": progress},
        "filament_switch_sensor filament_sensor": {"filament_detected": detected},
    }
    asyncio.run(w.update(diff))


def events(capsys) -> list[str]:
    return [line.split(" ", 1)[1] for line in capsys.readouterr().out.splitlines()]


def test_sensor_change_mid_print_is_a_runout_alert(capsys):
    w = watcher({"gcode_end_byte": 1_000_000})
    sensor(w, 500_000, 0.5, True)
    sensor(w, 500_100, 0.5, False)
    assert events(capsys) == ["filament sensor — toolhead sensor went from filament to none"]


def test_sensor_change_in_the_end_routine_is_only_logged(capsys):
    w = watcher({"gcode_end_byte": 1_000_000})
    sensor(w, 999_000, 0.99, True)
    sensor(w, 999_900, 0.99, False)
    out = events(capsys)
    assert len(out) == 1 and out[0].startswith("filament unloaded")
    assert classify("filament unloaded") is None


def test_without_metadata_progress_decides(capsys):
    w = watcher({})
    sensor(w, 0, 0.999, True)
    sensor(w, 0, 0.999, False)
    assert events(capsys)[0].startswith("filament unloaded")
