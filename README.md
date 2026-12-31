# k2-mcp

An MCP server and command-line tools for a **Creality K2** (with CFS) over the local
network. It talks to the printer's Moonraker API, Creality's own LAN websocket, and its
WebRTC camera.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and the printer on your network.

```sh
git clone https://github.com/chutch3/k2-mcp && cd k2-mcp
uv sync
export K2_HOST=192.0.2.10   # your printer's IP or hostname
```

Register the MCP server with Claude Code:

```sh
claude mcp add k2 --scope user -e K2_HOST=192.0.2.10 -- uv run --directory /path/to/k2-mcp k2-mcp
```

### Camera (optional)

The K2 camera only speaks WebRTC, so snapshots go through a local
[go2rtc](https://github.com/AlexxIT/go2rtc) bridge using its built-in Creality support.
Download the go2rtc binary for your platform into `bin/go2rtc`; `go2rtc.yaml` binds its API
to localhost only. The `snapshot` tool starts the bridge when it's needed.

## MCP tools

| tool | what it does |
|---|---|
| `status` | state, file, progress, layer (from the printer), time left, temperatures, live pressure advance, whether the toolhead sensor sees filament, CFS slot colours and materials (up to 4 units) or the spool holder, error flags; Klipper's own state and reason when it isn't ready (after a shutdown the print state is stale), and when a touchscreen routine is running; the printer computer's free memory and uptime, with a warning when memory is low (it can freeze the printer mid-print) |
| `wait` | block until `hot` (heaters at target), `bed_soaked`, `first_layer`, `layer` (with `layer=N`), `paused`, `done` or any change; returns early on errors |
| `heat`, `move_bed` | set bed/nozzle targets (bounded), `wait=True` to block until they're reached, `home=True` to home first while the nozzle is cool (`hot_home=True` homes Z hot anyway, after a nozzle wipe, once the user accepts it); move the bed when idle |
| `move`, `extrude` | move the toolhead to a named spot or X/Y within the axis limits; push or retract filament through a hot nozzle; `extrude(photo=True)` is a flow test that pushes the strand out at the bed centre and photographs it (`raise_bed=True` brings the empty bed up under it) |
| `load`, `unload` | load a CFS slot to the toolhead (`load("A")`, or `"2B"` for another unit) the way the touchscreen does: heat, cut and pull back the old filament, feed, flush and park; unload the toolhead back into the CFS. Each checks the CFS and the toolhead sensor afterwards and says if they disagree |
| `moisture_test` | check whether the loaded filament is wet: heat to its print temperature, push a slow test strand out at the bed centre in view of the camera, cool it with the part fan and photograph it, then wipe the nozzle with the printer's own routine and turn the heater off; `raise_bed=True` (bed empty) brings the bed up under the nozzle so the strand lands on the plate, homing Z first while the nozzle is cool |
| `clean_nozzle` | wipe the nozzle on the silicone wiper at the purge spot with the printer's own routine (the wipe a print starts with); a cool nozzle is heated for it (`nozzle=` or a calibrated `filament=`) and turned off again; hard buildup still needs a brass brush; needs every axis homed |
| `pause`, `resume`, `cancel` | job control (`cancel` needs `confirm=True`) |
| `snapshot`, `light` | camera frame (optional zoom/crop; `inspect=True` brings the bed up into view after a print, see below); chamber light |
| `timelapses`, `download_timelapse` | list and download the printer's own timelapse videos |
| `files`, `upload`, `history` | G-code on the printer, upload (optionally start), past jobs |
| `check_gcode` | read a local sliced file before printing: time, filament per CFS slot and temperatures, the settings that change part size (flow, fan, hole/contour/elephant-foot compensation, shrinkage), brim/supports, retraction, z-hop and wipe on loops, each part's base, height and brim, with warnings, including a filament that doesn't match its calibration, and (printer reachable) a tool whose CFS slot is missing, empty or holds another material, and a filament whose slice leaves pressure advance to whatever the printer holds (with that value); with `project=` the `.3mf` it came from, also the settings made on single parts and the presets the project stores |
| `measure_gcode` | sizes a slice will print at one height: each part's outside there and overall, and its holes (round, hex across flats, or slot), after the slicer's compensation |
| `calibration_math` | new flow ratio from a flow ratio pass, hole compensation from the tolerance test, with what the test's labels mean |
| `calibration` | keep the settings each filament was calibrated to (flow ratio, fan, hole compensation, retraction, z-hop, ...) on this computer, so `check_gcode` can warn when a slice drifts from them |
| `diagnose` | recent errors from the console (timestamped, optionally only the last N minutes) and `klippy.log`, with known K2 codes explained; the latest shutdown: when, why, errors and board shutdowns in the 30 s before, the last nozzle reading, whether the printer's computer froze (and that a heater error then is only a side effect), and which apps connected just before (an emergency stop tapped on a phone's web page shows up here); the printer computer's free memory |
| `restart_firmware` | restart Klipper (`FIRMWARE_RESTART`) to clear a shutdown; refused during a print or screen routine on a ready printer, waits until ready; heaters go off and axes need homing |
| `printer_config` | read the printer's loaded Klipper configuration (read-only): every section grouped by kind, or one section or setting by exact or partial name, e.g. `printer_config("chamber")` or `printer_config("extruder", "max_temp")`; long macro bodies cut unless `full=True`, password-like keys hidden |
| `dry` | dry a filament spool on the heated bed: `dry("start", "PETG-CF", spool_on_bed=True)` holds the chamber at the material's drying temperature (PETG-CF 65°C for 8 h; `temp=`/`hours=` override) by moving the bed target, caps it with the chamber fan, and watches in the background with phone alerts; `dry("off")`, `dry("status")`. See below |
| `gcode` | raw G-code, with config-changing commands (and `FIRMWARE_RESTART`, see `restart_firmware`) blocked, and so are commands that set or bypass a position the printer hasn't measured (`SET_KINEMATIC_POSITION`, `FORCE_MOVE`, `SET_STEPPER_ENABLE`) |

`heat`, `move_bed`, `move`, `extrude`, `load`, `unload`, `moisture_test` and `clean_nozzle` refuse while the printer is busy outside a print, which is what a touchscreen Load, Unload or Flush looks like, so they never fight a routine started on the screen. `move` and `move_bed` also refuse when the axes they need aren't homed; pass `home=True` to home first, once nobody's hands are in the printer. Commands from this server run one at a time: calls made together queue in order instead of refusing each other, and turning heaters off or cancelling always goes through.

`snapshot(inspect=True)` is for looking at a finished print, which the K2 leaves on a lowered
bed. It raises the bed to the last print's height plus 15 mm below the nozzle (never nearer than
50 mm), takes the shot and moves the bed back. It only moves when the printer is idle with Z
homed. The height comes from the slicer's own `max_z_height` line in the last finished print's
file and must agree with Moonraker's figures (within 2 mm); it refuses when the height can't be
confirmed, when that file was replaced after it printed, or when the bed is already about that
close. If a print starts meanwhile the bed is left alone. It assumes the last print is what is on
the bed, so don't use it after putting something taller there.

### Calibration record

After calibrating a filament (OrcaSlicer's flow ratio and tolerance tests), save the result from a
slice made with the final settings: `calibration("save", gcode="~/part.gcode")`, or give single
values such as `flow_ratio=0.812`. It is kept per OrcaSlicer filament preset in
`~/.config/k2-mcp/calibration.json` (or `$K2_CONFIG_DIR`). `check_gcode` then warns when a slice
uses other values or another preset, which is what happens when an older project brings back its
own copy of the uncalibrated system filament, and flags filaments that were never calibrated.
Settings set on single parts in OrcaSlicer aren't written into the G-code; pass the project to
`check_gcode(path, project="~/model.3mf")` to list them, along with the presets the project
stores (OrcaSlicer loads those when it opens the project, in place of your saved ones).

## Command-line tools

`k2-mcp` with no arguments runs the MCP server. Its subcommands are for people, status bars
and scripts:

```sh
uv run k2-mcp status                          # K2 ▕████████▋     ▏43% · L44/158 · 23m left · 245/70°C · ▸ PLA  PETG ...
uv run k2-mcp status --plain                  # the slots as text: ▸A:PLA B:PETG C:- D:PLA
uv run k2-mcp status --json                   # the same as JSON
uv run k2-mcp watch --until done --progress 25   # one line per event: first layer, pauses, errors, finish
uv run k2-mcp snap                            # camera preview in the terminal
uv run k2-mcp snap --live                     # live video in the browser
```

### Progress in a status bar

`k2-mcp status` prints one line and always exits 0. When the printer can't be reached it
prints `K2 offline`, so anything that runs a command on a timer can show it.

At the end of the line each CFS slot is a block in its filament's colour with the material written
on it (dimmed with `-` when empty). With two CFS units the names shrink to 4 letters, and with
three or four (up to 16 slots) the blocks are colour only, except the slot in use, which keeps its
full name. With no CFS it shows the spool holder, if its colour is set on the touchscreen. During a
print `▸` marks the slot the file feeds from. The printer doesn't report which slot is loaded at
other times, so nothing is marked then. The colours and materials come from the CFS, so after
swapping a spool by hand, set the slot on the touchscreen. The blocks use 24-bit colour codes; where
those don't show (tmux status bars, `watch` without `-c`), use `--plain`. Some examples:

```sh
# Claude Code: ~/.claude/settings.json
"statusLine": {"type": "command", "command": "uv run --directory /path/to/k2-mcp k2-mcp status"}

# tmux: ~/.tmux.conf
set -g status-right '#(uv run --directory /path/to/k2-mcp k2-mcp status --plain)'
set -g status-interval 10

# a spare terminal
watch -c -n 10 uv run --directory /path/to/k2-mcp k2-mcp status
```

`k2-mcp watch` subscribes to Moonraker's websocket, so events arrive as they happen. It's
designed to run as a background task an agent can react to.

### Phone alerts (optional)

`k2-mcp watch` can push events to your phone through [ntfy](https://ntfy.sh). Install the ntfy
app, subscribe to a long random topic name (on the public server the name is the only
protection), and pass the topic URL:

```sh
export K2_NTFY=https://ntfy.sh/k2-some-long-random-name
uv run k2-mcp watch --until done
```

| Event | Priority |
|---|---|
| print error, printer error, heater off target, lost contact, Klipper down | urgent, with a camera snapshot |
| print paused (including a filament runout) | high, with a camera snapshot |
| print complete, print cancelled | default |
| first layer done, filament sensor change | low |

The toolhead sensor going empty during the end-of-print routine is the K2 pulling filament back
into the CFS, so it's only logged (`filament unloaded`), not sent.

For a self-hosted ntfy server with access control, set `K2_NTFY_TOKEN` to an access token.

The quickest setup on Android is `alerts("setup")` from the agent, or `k2-mcp ntfy-setup` in a
terminal. The first time it makes a random topic, saves it in the private settings file below,
and opens an image with its QR code: scan it with your phone's camera to open the ntfy app on that
topic and subscribe. Later runs reuse the same topic and show the same code, for another phone or
a reinstall (`new_topic=True` / `--new` makes a new one). It never prints the topic, so it stays
out of logs and agent sessions; delete the image once scanned. The MCP server uses the topic
straight away; `--server` picks a self-hosted server and `--terminal` draws the code in your
terminal instead.

While `k2-mcp watch` runs, every alert gets **Status** and **Snapshot** buttons, and you can also
publish to the same topic from the ntfy app:

| Message | Reply |
|---|---|
| `status` | progress, layer, time left, temperatures, CFS slots |
| `snapshot` (or `photo`) | the same, with a camera photo |
| `help` (or `?`) | the list of commands |

Anything else is ignored, and so are the watcher's own messages (they all have a title). Commands
are read-only: nothing sent to the topic can move, heat, pause or stop the printer, since on the
public server anyone who learns the topic can publish to it. The watcher answers at most one
command every 10 s and ignores commands more than 2 minutes old.

To keep the topic out of shell history and agent commands, put it in a private settings file
instead. `k2-mcp watch` and the MCP server read `K2_*` lines from `~/.config/k2-mcp/env` (or
`$K2_CONFIG_DIR/env`); variables already set in the environment win, and the file is ignored
unless only you can read it:

```sh
mkdir -p ~/.config/k2-mcp
(umask 077; printf 'K2_NTFY=https://ntfy.sh/k2-some-long-random-name\n' > ~/.config/k2-mcp/env)
```

From an agent, set `K2_NTFY` in that file or the MCP server's environment and use the tools instead:

- `alerts("on")` starts `k2-mcp watch` in the background for the current or next print. It
  outlives the agent session, stops when the print ends, and (on Linux, `keep_awake=True`)
  keeps the computer from sleeping until then. `alerts("status")` shows the latest events,
  `alerts("off")` stops it.
- `upload(path, start=True, alerts=True)` uploads, starts the print and turns alerts on in one call.
- `notify(message, priority=3, photo=False)` sends a one-off notification, e.g. a test.

### Drying filament on the bed

A spool that needs drying hotter than a dryer goes (PETG and PETG-CF want 65°C) can dry on the
printer: lay it flat on the bed, close the printer, then `dry("start", "PETG-CF", spool_on_bed=True)`
from an agent, or `k2-mcp dry run --material PETG-CF` in a terminal.

- The bed is the heater and the chamber sensor the thermometer: the bed target starts 25°C above
  the drying temperature and moves 5°C every 5 minutes (50–100°C) so the chamber air settles at it.
  The chamber fan is set to vent 3°C above it, which caps overshoot.
- Drying temperatures: PLA 45°C, TPU 50°C, PETG 65°C, PETG-CF 65°C (8 h), ABS, ASA, PC and nylon
  70°C. Variants and brand names find their family (`Fiberon PETG-rCF08` is PETG-CF).
- With `K2_NTFY` set, the phone hears about a chamber 8°C over, a bed that doesn't hold, the printer
  starting to move, Klipper stopping, the printer going offline, the halfway point (flip the
  spool) and the end.
- At the end, on `dry("off")` / `k2-mcp dry off`, Ctrl-C or a failure, the bed goes off and the fan
  returns to its own target. On Linux a systemd timer does the same 15 minutes after the planned
  end if the process died, and the computer is kept awake meanwhile.
- If a print or homing starts, the dry stops and leaves the heaters to it. Homing raises the bed to
  the nozzle, so don't start either while the spool is on the bed.
- `status` and the status bar show `drying PETG-CF: chamber 63/65°C, bed 95°C, 5h12m left`.
- Weighing the spool before and after shows how much water came out; it's dry once it stops
  getting lighter.

## Development

```sh
uv sync
uv run pre-commit install
```

Checks: ruff, ty, pytest, gitleaks, and
[agent-hooks](https://github.com/chutch3/agent-hooks) (`no-untagged-comments`).

### Releasing

Releases are automated with [python-semantic-release](https://python-semantic-release.readthedocs.io)
from conventional commits. Pull requests are squash-merged, so the PR title becomes the commit
on `main` and decides the bump: `feat:` is a minor release, `fix:` and `perf:` a patch, and
`ci:`, `chore:`, `docs:`, `test:` don't release.

- **Stable:** every Monday at 13:00 UTC, or on demand, the Release workflow runs every check,
  then bumps the version, updates `CHANGELOG.md` and `uv.lock`, commits `chore: release X.Y.Z`,
  tags it and publishes the GitHub release.
- **Alpha / beta:** run the Release workflow on any branch, a PR's included, with channel
  `alpha` or `beta`. It tags the branch's current commit (`v0.3.0-alpha.1`) and publishes a
  GitHub prerelease without committing anything to the branch.

```sh
gh workflow run release.yml                                  # stable, from main
gh workflow run release.yml --ref my-branch -f channel=alpha # prerelease from a branch
```

CI runs every pre-commit hook on pushes to `main` and on pull requests.

## License

MIT
