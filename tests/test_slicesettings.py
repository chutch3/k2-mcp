from k2_mcp import slicesettings as ss
from k2_mcp.gcodecheck import check, settings


def test_slot_values_reads_one_slot_and_skips_disabled_pressure_advance(gcode):
    cfg = settings(gcode())
    a, b = ss.slot_values(cfg, 0), ss.slot_values(cfg, 1)
    assert a["flow_ratio"] == 0.812 and a["fan_max"] == 50 and a["hole_comp"] == 0.1
    assert "pressure_advance" not in a
    assert b["pressure_advance"] == 0.04 and b["shrink"] == 100


def test_check_shows_size_settings(gcode):
    out = check(gcode())
    assert "flow 0.812, fan max 50%" in out
    assert "hole compensation 0.1 mm" in out and "settings on single parts aren't in the G-code" in out
    assert "calibration" not in out


def test_names_keeps_commas_and_semicolons_inside_quotes():
    assert ss.names('"Pink, 230 @K2";"A;B @K2";;"C"') == ["Pink, 230 @K2", "A;B @K2", "", "C"]


def test_preset_name_with_a_comma_lines_up_with_its_slot(gcode):
    out = check(
        gcode(
            filament_settings_id='"PETG, CF @K2";"PLA @System"',
            inherits_group='"0.2mm Std @K2";"PETG CF @System";;"K2 0.4 nozzle"',
            enable_pressure_advance="1,1",
        )
    )
    assert "slot A (T0): PETG, CF @K2" in out and "warnings: none" in out


TRAVEL = {
    "retraction_length": "0.8",
    "z_hop": "0.2",
    "z_hop_types": "Slope Lift",
    "wipe_on_loops": "1",
    "filament_retraction_length": "nil,nil",
    "filament_z_hop": "nil,nil",
    "filament_z_hop_types": "nil,nil",
}


def test_travel_settings_come_from_the_printer_unless_the_filament_overrides_them(gcode):
    cfg = settings(gcode(**TRAVEL))
    a = ss.slot_values(cfg, 0)
    assert (a["retraction"], a["z_hop"], a["z_hop_type"], a["wipe_on_loops"]) == (0.8, 0.2, "Slope Lift", 1)
    cfg = settings(
        gcode(
            **{**TRAVEL, "filament_retraction_length": "nil,1.2", "filament_z_hop_types": "nil,Spiral Lift"}
        )
    )
    b = ss.slot_values(cfg, 1)
    assert b["retraction"] == 1.2 and b["z_hop_type"] == "Spiral Lift"
    assert ss.slot_values(cfg, 0)["retraction"] == 0.8


def test_check_shows_the_travel_settings(gcode):
    old = {**TRAVEL, "z_hop": "0.4", "z_hop_types": "Auto Lift", "wipe_on_loops": "0"}
    out = check(gcode(**old))
    assert "travel: retraction 0.8 mm | z-hop 0.4 mm | z-hop type Auto Lift | wipe on loops off" in out


def test_unknown_choices_are_dropped():
    assert ss.value("z_hop_type", "Sideways") is None and ss.value("z_hop_type", "Slope Lift") == "Slope Lift"
