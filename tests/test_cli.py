import json

import pytest

from k2_mcp import cli, status


def state(ps: dict, cr: dict | None = None, progress: float = 0.431, est: float | None = None) -> dict:
    return {
        "s": {
            "extruder": {"temperature": 245.2, "target": 245},
            "heater_bed": {"temperature": 69.8, "target": 70},
            "virtual_sdcard": {"progress": progress},
        },
        "ps": ps,
        "meta": {"estimated_time": est} if est else {},
        "cr": cr or {},
    }


def test_bar_fills_in_eighths():
    assert status.bar(0, 4) == "    "
    assert status.bar(0.5, 4) == "██  "
    assert status.bar(1, 4) == "████"
    assert status.bar(1 / 32, 4) == "▏   "
    assert status.bar(3 / 32, 4) == "▍   "
    assert status.bar(2, 4) == "████"


def test_printing_line_has_bar_layer_time_and_temps():
    f = status.facts(
        state(
            {"state": "printing", "filename": "case.gcode"},
            {"TotalLayer": 158, "layer": 44, "printLeftTime": 1380},
        )
    )
    assert f == {
        "state": "printing",
        "nozzle": 245,
        "bed": 70,
        "file": "case.gcode",
        "progress": 0.431,
        "layer": 44,
        "layers": 158,
        "left_s": 1380,
    }
    assert status.line(f, 8) == "K2 ▕███▌    ▏43% · L44/158 · 23m left · 245/70°C"


def test_layer_comes_from_z_without_the_printers_count():
    st = state({"state": "printing", "filename": "x.gcode"})
    st["s"]["toolhead"] = {"position": [0, 0, 9.0]}
    st["meta"] = {"layer_height": 0.2, "first_layer_height": 0.2, "object_height": 31.6}
    f = status.facts(st)
    assert (f["layer"], f["layers"]) == (45, 158)


def test_time_left_falls_back_to_the_slicer_estimate():
    f = status.facts(state({"state": "printing", "filename": "x.gcode"}, progress=0.5, est=7200))
    assert f["left_s"] == 3600 and "layers" not in f
    assert "1h00m left" in status.line(f)


def test_other_states_are_short():
    base = {"nozzle": 30, "bed": 25}
    assert status.line({"state": "standby", **base}) == "K2 standby · 30/25°C"
    assert status.line({"state": "complete", "file": "case.gcode", **base}) == "K2 done ✓ case.gcode"
    assert status.line({"state": "error", "message": "key831", **base}) == "K2 error: key831"
    assert status.line({"state": "paused", "progress": 0.1, **base}).startswith("K2 ⏸ ▕")
    assert status.line(status.OFFLINE) == "K2 offline"


def test_unreachable_printer_prints_offline_and_exits_cleanly(monkeypatch, capsys):
    from k2_mcp import server

    async def boom(*_a, **_k):
        raise OSError("no route")

    monkeypatch.setattr(server, "HOST", "192.0.2.1")
    monkeypatch.setattr(server, "_state", boom)
    status.main([])
    assert capsys.readouterr().out == "K2 offline\n"
    status.main(["--json"])
    assert json.loads(capsys.readouterr().out) == {"state": "offline"}


def test_no_arguments_runs_the_server(monkeypatch):
    from k2_mcp import server

    ran = []
    monkeypatch.setattr(server, "main", lambda: ran.append("serve"))
    cli.main([])
    cli.main(["serve"])
    assert ran == ["serve", "serve"]


def test_subcommands_get_their_own_arguments(monkeypatch):
    seen = {}
    monkeypatch.setitem(cli.COMMANDS, "status", lambda argv: seen.update(status=argv))
    cli.main(["status", "--json"])
    assert seen == {"status": ["--json"]}


def test_unknown_command_and_help(capsys):
    with pytest.raises(SystemExit, match="unknown command 'frob'"):
        cli.main(["frob"])
    cli.main(["--help"])
    assert "k2-mcp status" in capsys.readouterr().out


def test_layer_follows_z_between_reads_of_the_printers_count_and_time_counts_down():
    st = state(
        {"state": "printing", "filename": "x.gcode"}, {"TotalLayer": 158, "layer": 60, "printLeftTime": 1200}
    )
    st["s"]["toolhead"] = {"position": [0, 0, 13.4]}
    st["meta"] = {"first_layer_height": 0.2, "object_height": 31.6}
    f = status.facts(st, cr_age=30)
    assert (f["layer"], f["layers"], f["left_s"]) == (67, 158, 1170)


def test_printer_status_is_kept_a_minute_per_file(tmp_path, monkeypatch):
    path = tmp_path / "status-printer.json"
    status._keep(path, "a.gcode", {"TotalLayer": 158, "layer": 3, "printLeftTime": 60, "err": {}})
    cr, age = status._kept(path, "a.gcode") or ({}, -1)
    assert cr == {"TotalLayer": 158, "layer": 3, "printLeftTime": 60} and 0 <= age < 5
    assert status._kept(path, "b.gcode") is None
    monkeypatch.setattr(status.time, "time", lambda: 1e12)
    assert status._kept(path, "a.gcode") is None
    path.write_text("not json")
    assert status._kept(path, "a.gcode") is None
