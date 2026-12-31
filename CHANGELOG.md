# CHANGELOG

<!-- version list -->

## v0.3.0 (2026-12-31)

### Features

- Add a dry tool that holds the chamber at a filament's drying temperature with the bed and watches
  it with phone alerts
  ([`7fbdded`](https://github.com/chutch3/k2-mcp/commit/7fbddedd88f28e3eafc965bdda678ae3c38561f9))

- Add a moisture test that pushes a slow strand out in view of the camera and photographs it
  ([`f76c22f`](https://github.com/chutch3/k2-mcp/commit/f76c22fb47c7fcca5cc3379bb6b380d50cb0e472))

- Add home option to move and move_bed
  ([`9f929e4`](https://github.com/chutch3/k2-mcp/commit/9f929e49429a518c0206ba49d9e4cbf1d1cd3867))

- Add load and unload tools that run the cfs routines for a chosen slot
  ([`fa58a31`](https://github.com/chutch3/k2-mcp/commit/fa58a315be98c23443de38dca72039f1ee1abbcf))

- Add photo option to extrude and wait option to heat
  ([`149e3c7`](https://github.com/chutch3/k2-mcp/commit/149e3c7e078e9ddffef31d64ea0180a43b0c97b2))

- Answer read-only status and snapshot commands on the ntfy topic and add a qr code setup
  ([`b43d0c0`](https://github.com/chutch3/k2-mcp/commit/b43d0c0da6f416674bf452cc74de416791316056))

- Record retraction, z-hop and wipe on loops in calibration and flag slices that differ
  ([`97feae4`](https://github.com/chutch3/k2-mcp/commit/97feae4bcd7d8b2827545c8e45ecf8feea8b07d2))

- Run the server, status, watch and snap as subcommands of k2-mcp and add a one-line status for
  status bars
  ([`e98e395`](https://github.com/chutch3/k2-mcp/commit/e98e395481ace647f3ab1ba6bcbca887329e6376))

- Show klipper state, screen routines and live pressure advance, add restart_firmware and
  printer_config, warn when a slice leaves pressure advance to the printer and explain the last
  shutdown
  ([`63c96ec`](https://github.com/chutch3/k2-mcp/commit/63c96eccd44e21192065b5dd4bf48ca6dacaba17))

- Show printer memory and the filament sensor, wait for a layer, explain printer freezes in diagnose
  and refuse made-up positions
  ([`4773ea8`](https://github.com/chutch3/k2-mcp/commit/4773ea87346f552510431ec7cd45f8674870e79f))

### Refactoring

- Remove the calibration tool and its local record
  ([`3d12111`](https://github.com/chutch3/k2-mcp/commit/3d12111f124ab60321348586992c51678e2589ba))


## v0.2.0 (2026-12-28)

### Bug Fixes

- Report slow g-code as still running instead of failing
  ([`2f9f796`](https://github.com/chutch3/k2-mcp/commit/2f9f7968976745cc2750e650f6f7d94373e2291b))

### Continuous Integration

- Add ci and release workflows
  ([`06e7f19`](https://github.com/chutch3/k2-mcp/commit/06e7f19bed20faa30b6097279f3560e7443b6c73))

- Ignore the unfixed pillow imagemath advisory until a fix ships
  ([`92d4c3a`](https://github.com/chutch3/k2-mcp/commit/92d4c3aa702b38948371a048eef54c03a0cc7f98))

- Pin actions and hooks to commit shas and add supply-chain checks
  ([`b5a6d22`](https://github.com/chutch3/k2-mcp/commit/b5a6d22bb33b230aa93e15a9535860b1e03b46f8))

- Pin setup-uv to an existing release tag
  ([`c587176`](https://github.com/chutch3/k2-mcp/commit/c5871767a4bd0c914ec9b7357d8e852d922c36c7))

- Release with semantic-release on a schedule with manual alpha and beta prereleases
  ([`7b1465a`](https://github.com/chutch3/k2-mcp/commit/7b1465acfe8bb830d7cc075fd198f1d3bb70c842))

### Features

- Add an inspect snapshot that raises the bed to a safe height after a print and reuse creality
  status briefly
  ([`c4ac58b`](https://github.com/chutch3/k2-mcp/commit/c4ac58b81a59da5536d6a64acce218a1b2ce3328))

- Add check_gcode tool to review a sliced file before printing
  ([`7bd27f6`](https://github.com/chutch3/k2-mcp/commit/7bd27f62d79852dc8d5a1bd9e5cf6c9e4fcba616))

- Add hot option to wait for heaters to reach their targets
  ([`dc7579e`](https://github.com/chutch3/k2-mcp/commit/dc7579e6fe4c815be5c4690c3ad8d552cebbfefa))

- Add move and extrude tools that refuse while a print or screen routine runs
  ([`b8accc5`](https://github.com/chutch3/k2-mcp/commit/b8accc540fea698eed62c7534aa942b7ce4a674e))

- Add notify and alerts tools so phone alerts run from the MCP and keep the computer awake
  ([`9ae48fe`](https://github.com/chutch3/k2-mcp/commit/9ae48fec3ccb32ea00b84a350c9bc7b355613a58))

- Measure holes and outsides from g-code, list a project's per-part settings and work out
  calibration results
  ([`02ec1d6`](https://github.com/chutch3/k2-mcp/commit/02ec1d6f8d3544a339a49bf43c6996d5940890be))

- Push k2-watch alerts to ntfy with a camera snapshot
  ([`a62e310`](https://github.com/chutch3/k2-mcp/commit/a62e31004341bb4636d5fb50b09cdfc54fe1c7ce))

- Queue this server's printer commands and recheck briefly before calling the printer busy
  ([`02bde84`](https://github.com/chutch3/k2-mcp/commit/02bde84e5b7f9c1c546f2df05f7ac6be6ea97f38))

- Read the ntfy topic from a private settings file, skip the end-of-print unload alert and let
  upload turn alerts on
  ([`dbb7265`](https://github.com/chutch3/k2-mcp/commit/dbb7265fd3a677b7409bca1087dae5c1d3aae4e1))

- Record calibrated settings per filament and warn when a slice doesn't match them
  ([`8fffc68`](https://github.com/chutch3/k2-mcp/commit/8fffc68f1d61e7681523a1e53055a63e010c6737))

- Timestamp diagnose output, filter it by recent minutes and explain more K2 error codes
  ([`5adb71f`](https://github.com/chutch3/k2-mcp/commit/5adb71fa5196495c6403c58d69f81ccee0304987))


## v0.1.0 (2026-12-21)

- Initial Release
