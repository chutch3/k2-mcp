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


def test_names_keeps_commas_and_semicolons_inside_quotes():
    assert calib.names('"Pink, 230 @K2";"A;B @K2";;"C"') == ["Pink, 230 @K2", "A;B @K2", "", "C"]


def test_preset_name_with_a_comma_lines_up_with_its_slot(gcode):
    out = check(
        gcode(
            filament_settings_id='"PETG, CF @K2";"PLA @System"',
            inherits_group='"0.2mm Std @K2";"PETG CF @System";;"K2 0.4 nozzle"',
        ),
        {"PETG, CF @K2": calib.stamp({"flow_ratio": 0.812})},
    )
    assert "slot A (T0): PETG, CF @K2" in out and "warnings: none" in out
    assert parents(settings(gcode(filament_settings_id='"PETG, CF @K2";"PLA @System"'))) == [
        "PETG CF @System",
        "",
    ]


def test_bad_entries_are_skipped_not_fatal(tmp_path, gcode):
    path = tmp_path / "cal.json"
    path.write_text(
        '{"A": 1, "B": {"values": [1]}, "PETG CF @K2": {"values": {"flow_ratio": "0.98x", "fan_max": 50}}}'
    )
    recs, bad = calib.load_checked(path)
    assert bad == ["A"]
    assert recs["B"]["values"] == {} and recs["PETG CF @K2"]["values"] == {"fan_max": 50.0}
    assert "slot A" in check(gcode(), recs)
    assert calib.describe("PETG CF @K2", recs["PETG CF @K2"])


def test_non_object_record_is_an_error_not_overwritten(tmp_path):
    path = tmp_path / "cal.json"
    path.write_text("[1, 2]")
    try:
        calib.load(path)
    except RuntimeError as e:
        assert "isn't a JSON object" in str(e)
    else:
        raise AssertionError("expected an error")


def test_save_leaves_no_temp_files(tmp_path):
    path = tmp_path / "cal.json"
    calib.save({"X": calib.stamp({"flow_ratio": 1})}, path)
    calib.save({"Y": calib.stamp({"flow_ratio": 1})}, path)
    assert [p.name for p in tmp_path.iterdir()] == ["cal.json"]
    assert list(calib.load(path)) == ["Y"]


def test_sibling_match_needs_exactly_one_and_no_generic_parent():
    one = {"PETG CF @K2": calib.stamp({"flow_ratio": 0.812}, parent="PETG CF @System")}
    hit = calib.find(one, "PETG CF @System", "")
    assert hit is not None and hit[0] == "PETG CF @K2"
    two = {**one, "PETG CF fast @K2": calib.stamp({"flow_ratio": 0.9}, parent="PETG CF @System")}
    assert calib.find(two, "PETG CF @System", "") is None
    generic = {"Brand Y PLA @K2": calib.stamp({"flow_ratio": 0.95}, parent="Generic PLA @System")}
    assert calib.find(generic, "Brand X PLA @K2", "Generic PLA @System") is None
