from k2_mcp import calibration as calib
from k2_mcp.gcodecheck import check, parents, settings


def test_slot_values_reads_one_slot_and_skips_disabled_pressure_advance(gcode):
    cfg = settings(gcode())
    a, b = calib.slot_values(cfg, 0), calib.slot_values(cfg, 1)
    assert a["flow_ratio"] == 0.812 and a["fan_max"] == 50 and a["hole_comp"] == 0.1
    assert "pressure_advance" not in a
    assert b["pressure_advance"] == 0.04 and b["shrink"] == 100


def test_parents_line_up_with_filament_slots(gcode):
    assert parents(settings(gcode())) == ["PETG CF @System", ""]


def test_save_load_and_update_merge(tmp_path):
    path = tmp_path / "cal.json"
    recs: dict = {}
    calib.update(recs, "PETG CF @K2", {"flow_ratio": 0.855}, "pass 1", "PETG CF @System")
    calib.update(recs, "PETG CF @K2", {"flow_ratio": 0.812, "hole_comp": 0.1})
    calib.save(recs, path)
    rec = calib.load(path)["PETG CF @K2"]
    assert rec["values"] == {"flow_ratio": 0.812, "hole_comp": 0.1}
    assert rec["notes"] == "pass 1" and rec["parent"] == "PETG CF @System"
    assert calib.load(tmp_path / "missing.json") == {}


def test_matching_preset_with_same_values_has_no_warning():
    recs = {"PETG CF @K2": calib.stamp({"flow_ratio": 0.812})}
    assert calib.compare(recs, "PETG CF @K2", "PETG CF @System", {"flow_ratio": 0.812}) == []


def test_reverted_project_on_the_system_preset_is_caught():
    recs = {"PETG CF @K2": calib.stamp({"flow_ratio": 0.812, "hole_comp": 0.1}, parent="PETG CF @System")}
    warns = calib.compare(recs, "PETG CF @System", "", {"flow_ratio": 0.95, "hole_comp": 0})
    assert "not your calibrated preset PETG CF @K2" in warns[0]
    assert "flow ratio 0.95 (calibrated 0.812)" in warns[1]
    assert "hole compensation 0 mm (calibrated 0.1)" in warns[1]


def test_uncalibrated_filament_is_flagged():
    assert "no calibration recorded" in calib.compare({}, "PLA Wood @System", "", {})[0]


def test_check_shows_size_settings_and_calibration_warnings(gcode):
    recs = {"PETG CF @K2": calib.stamp({"flow_ratio": 0.9})}
    out = check(gcode(), recs)
    assert "flow 0.812, fan max 50%" in out
    assert "hole compensation 0.1 mm" in out and "settings on single parts aren't in the G-code" in out
    assert "slot A: differs from calibration: flow ratio 0.812 (calibrated 0.9)" in out
    assert "calibration" not in check(gcode()).split("warnings")[1]
