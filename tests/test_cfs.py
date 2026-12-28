import asyncio

from k2_mcp import cfs, server, status
from k2_mcp.gcodecheck import check

NONE = ["-1", "-1", "-1", "-1"]


def unit(colours: list[str], kinds: list[str] | None = None) -> dict:
    return {"state": "connect", "color_value": colours, "material_type": kinds or ["000001"] * 4}


def box(*units: dict, materials: dict[str, str] | None = None, **extra) -> dict:
    """A Moonraker box object with the given units as T1, T2, ..., the rest absent."""
    out: dict = {"state": "connect", **extra}
    for i in range(4):
        out[f"T{i + 1}"] = units[i] if i < len(units) else {"state": None, "color_value": NONE}
    out["same_material"] = [["000001", "0", [slot], name] for slot, name in (materials or {}).items()]
    return out


ONE = box(
    unit(["0fff014", "0f4e076", "-1", "0fc9da9"], ["000001", "000001", "-1", "000014"]),
    materials={"T1A": "PLA", "T1B": "PLA", "T1D": "PETG-CF"},
)


def test_one_unit_lists_four_slots_with_colour_and_material():
    assert cfs.slots(ONE) == [
        {"slot": "T1A", "unit": 1, "colour": "#FFF014", "material": "PLA"},
        {"slot": "T1B", "unit": 1, "colour": "#F4E076", "material": "PLA"},
        {"slot": "T1C", "unit": 1, "colour": None, "material": None},
        {"slot": "T1D", "unit": 1, "colour": "#FC9DA9", "material": "PETG-CF"},
    ]


def test_four_units_give_sixteen_slots():
    b = box(*[unit(["0ff0000"] * 4) for _ in range(4)])
    found = cfs.slots(b)
    assert len(found) == 16 and found[-1]["slot"] == "T4D" and found[-1]["material"] == "unknown material"


def test_no_cfs_shows_the_spool_holder_only_when_it_is_set():
    assert cfs.slots({}) == []
    assert cfs.slots(box(), {"color_value": "-1", "material_type": "-1"}) == []
    assert cfs.slots(None, {"color_value": "0112233", "material_type": "000001"}) == [
        {"slot": "spool", "unit": 0, "colour": "#112233", "material": None}
    ]


def test_tools_map_onto_units_and_through_the_printers_map():
    assert [cfs.tool_slot(t) for t in (0, 3, 4, 15)] == ["T1A", "T1D", "T2A", "T4D"]
    assert cfs.tool_slot(0, {"map": {"T1A": "T1C"}}) == "T1C"
    assert cfs.tool_slot(0, {"map": {"T1A": "junk"}}) == "T1A"


def test_compare_warns_on_material_empty_slot_and_missing_unit():
    got = cfs.compare([(0, "PETG-CF", ""), (2, "PLA", ""), (5, "PLA", ""), (3, "PETG", "#FC9DA9")], ONE)
    assert got == [
        ("warn", "T0 feeds from T1A: the slice is for PETG-CF but T1A holds PLA"),
        ("warn", "T2 feeds from T1C, which the CFS reports empty"),
        ("warn", "T5 feeds from T2B, but there is no CFS 2 (connected: CFS 1)"),
        ("note", "T3 feeds from T1D: the slice is for PETG, T1D is set to PETG-CF"),
    ]


def test_compare_notes_another_colour_and_accepts_a_match():
    assert cfs.compare([(0, "PLA", "#FFF014"), (1, "PLA", "#F0E070")], ONE) == []
    assert cfs.compare([(0, "PLA", "#000000")], ONE) == [
        ("note", "T0 feeds from T1A: the slice's colour is #000000, T1A holds #FFF014")
    ]


def test_without_a_cfs_only_a_multi_filament_slice_is_a_problem():
    assert cfs.compare([(0, "PLA", "")], {}) == []
    assert cfs.compare([(0, "PLA", ""), (1, "PLA", "")], {})[0][0] == "warn"


def test_first_tool():
    assert cfs.first_tool("G28\nT3\nG1 X1\nT0\n") == 3
    assert cfs.first_tool("G28\n; T1 in a comment\nM104 S200 T0\n") is None


def test_check_gcode_reports_the_slot_and_warns_on_a_mismatch(gcode):
    path = gcode()  # note: T0 is PETG-CF in the shared header
    out = check(path, loaded=(ONE, {}))
    assert "CFS: T0 → T1A holds PLA #FFF014" in out
    assert "  - T0 feeds from T1A: the slice is for PETG-CF but T1A holds PLA" in out
    out = check(path, loaded=({}, {}))
    assert "CFS: none connected, so it prints from the spool holder" in out


def test_check_gcode_tool_still_works_when_the_printer_is_offline(gcode, monkeypatch):
    async def down(*objs):
        raise RuntimeError("printer unreachable")

    monkeypatch.setattr(server, "_query", down)
    out = asyncio.run(server.check_gcode(str(gcode())))
    assert out.startswith("file: part.gcode") and "(CFS not checked: the printer didn't answer" in out


def test_status_tool_lists_units_and_the_spool_holder():
    assert server._cfs_lines(ONE) == ["CFS T1: A=#FFF014 PLA B=#F4E076 PLA C=- D=#FC9DA9 PETG-CF"]
    assert server._cfs_lines({}, {"color_value": "0112233"}) == ["spool holder: #112233"]
    assert server._cfs_lines({}) == ["CFS: none connected"]


def test_status_line_shows_slots_and_marks_the_one_printing():
    st = {
        "s": {
            "extruder": {"temperature": 220, "target": 220},
            "heater_bed": {"temperature": 60, "target": 60},
            "virtual_sdcard": {"progress": 0.5},
            "box": ONE,
        },
        "ps": {"state": "printing", "filename": "x.gcode"},
        "meta": {},
        "cr": {"TotalLayer": 100, "layer": 50},
        "tool": 1,
    }
    f = status.facts(st)
    assert f["active"] == "T1B"
    assert status.swatches(f, plain=True) == "A:PLA ▸B:PLA C:- D:PETG-CF"
    coloured = status.swatches(f)
    # note: light yellow gets dark text, the empty slot is dimmed
    assert "\x1b[48;2;255;240;20m\x1b[38;2;0;0;0m PLA \x1b[0m" in coloured
    assert "▸\x1b[48;2;244;224;118m" in coloured and "\x1b[2m C - \x1b[0m" in coloured
    assert status.line(f, plain=True).endswith("220/60°C · A:PLA ▸B:PLA C:- D:PETG-CF")
    st["ps"]["state"] = "standby"
    assert "active" not in status.facts(st)


def test_status_line_groups_units_and_shows_the_spool_holder():
    f = {"cfs": cfs.slots(box(unit(["0ff0000"] * 4), unit(["0ff0000"] * 4)), {"color_value": "0112233"})}
    assert status.swatches(f, plain=True) == "ABCD  ABCD  spool:set"
    dark = status.swatches({"cfs": [{"slot": "T1A", "unit": 1, "colour": "#202020", "material": "PETG-CF"}]})
    assert "\x1b[38;2;255;255;255m PETG-CF " in dark


def test_start_routine_shows_layer_zero_not_the_purge_height():
    st = {
        "s": {
            "extruder": {"temperature": 250, "target": 250},
            "heater_bed": {"temperature": 60, "target": 60},
            "virtual_sdcard": {"progress": 0.005},
            "toolhead": {"position": [0, 0, 5.4]},
        },
        "ps": {"state": "printing", "filename": "x.gcode"},
        "meta": {"first_layer_height": 0.2, "object_height": 19.8},
        "cr": {"TotalLayer": 100, "layer": 0},
    }
    f = status.facts(st)
    assert (f["layer"], f["layers"]) == (0, 100)


def test_printing_files_first_tool_is_read_once_per_file(tmp_path, monkeypatch):
    calls = []

    class Reply:
        content = b"; header\nSTART_PRINT\nT2\nG1 X1\n"

    async def req(method, path, **kw):
        calls.append((path, kw["headers"]["Range"]))
        return Reply()

    monkeypatch.setattr(server, "_req", req)
    keep = tmp_path / "status-tool.json"
    assert asyncio.run(status._tool(keep, "my case.gcode", {"gcode_start_byte": 100})) == 2
    assert asyncio.run(status._tool(keep, "my case.gcode", {})) == 2
    assert calls == [("/server/files/gcodes/my%20case.gcode", f"bytes=0-{100 + status.TOOL_SCAN_BYTES}")]


def test_sixteen_slots_shrink_to_colour_but_keep_the_one_in_use_named():
    b = box(*[unit(["0ff0000", "00000ff", "-1", "0ffffff"]) for _ in range(4)], materials={"T1B": "PETG-CF"})
    f = {"cfs": cfs.slots(b), "active": "T1B"}
    assert status.swatches(f, plain=True) == "A▸B:PETG-CF-D  AB-D  AB-D  AB-D"
    coloured = status.swatches(f)
    assert " PETG-CF " in coloured and coloured.count("\x1b[48;2;255;0;0m  \x1b[0m") == 4
    two = {"cfs": cfs.slots(box(unit(["0ff0000"] * 4), unit(["0ff0000"] * 4), materials={"T1A": "PETG-CF"}))}
    assert status.swatches(two, plain=True).startswith("A:PETG B:? ")


def test_no_cfs_shows_the_spool_holder_or_nothing():
    holder = {"cfs": cfs.slots({}, {"color_value": "0112233", "material_type": "000001"})}
    assert status.swatches(holder, plain=True) == "spool:set"
    assert "\x1b[48;2;17;34;51m" in status.swatches(holder)
    assert status.swatches({"cfs": cfs.slots({}, {"color_value": "-1", "material_type": "-1"})}) == ""
