import asyncio
import json

from k2_mcp import calibration as calib
from k2_mcp import server


def run(**kw):
    return asyncio.run(server.calibration(**kw))


def test_record_is_in_the_test_config_dir():
    assert "k2-mcp-test-" in str(calib.RECORD)


def test_save_picks_the_slot_the_print_uses_when_names_repeat(gcode):
    p = gcode(
        filament_settings_id='"PLA @K2";"PLA @K2"',
        filament_flow_ratio="0.9,0.95",
        **{"filament used [g]": "0.00, 12.5"},
    )
    out = run(action="save", filament="PLA @K2", gcode=str(p))
    assert "flow ratio 0.95" in out
    run(action="forget", filament="PLA @K2")


def test_save_refuses_a_file_without_filament_weights(gcode):
    p = gcode()
    p.write_text("\n".join(line for line in p.read_text().splitlines() if "filament used [g]" not in line))
    assert "doesn't say which filaments it uses" in run(action="save", gcode=str(p))


def test_check_gcode_survives_a_bad_record(gcode):
    calib.RECORD.parent.mkdir(parents=True, exist_ok=True)
    calib.RECORD.write_text(json.dumps({"PETG CF @K2": 1}))
    try:
        out = asyncio.run(server.check_gcode(str(gcode())))
        assert "skipped because they aren't readable: PETG CF @K2" in out
    finally:
        calib.RECORD.unlink()


def test_save_takes_travel_settings_and_checks_the_z_hop_type():
    try:
        out = run(
            action="save",
            filament="PETG @K2",
            retraction=0.8,
            z_hop=0.2,
            z_hop_type="slope lift",
            wipe_on_loops=True,
        )
        assert "retraction 0.8 mm, z-hop 0.2 mm, z-hop type Slope Lift, wipe on loops on" in out
        assert "must be one of Auto Lift" in run(action="save", filament="PETG @K2", z_hop_type="sideways")
    finally:
        run(action="forget", filament="PETG @K2")
