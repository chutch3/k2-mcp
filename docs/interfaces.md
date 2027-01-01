# Interfaces between the printer, slicer and notification MCPs

Draft. Goal: each MCP does one job and knows nothing about the others; the agent connects them.

## Domain model

```mermaid
erDiagram
    MODEL ||--o{ GCODE : "sliced into"
    GCODE }o--|| PRINTER_PROFILE : "made for"
    GCODE }o--o{ FILAMENT_VERSION : "made with"
    FILAMENT ||--|{ FILAMENT_VERSION : has
    PRINTER }o--|| PRINTER_PROFILE : "is a"
    PRINTER ||--|{ SLOT : has
    SLOT |o--o| SPOOL : holds
    SPOOL }o--|| FILAMENT : "is a"
    JOB }o--|| GCODE : prints
    JOB }o--|| PRINTER : "runs on"
    JOB }o--o{ SPOOL : uses
    JOB ||--o| OUTCOME : "ends with"
```

| Entity | Is | Owned by |
|---|---|---|
| Model | the geometry and its project overrides | slicer MCP |
| G-code | one slice of a model for one printer profile; printed many times | slicer MCP |
| Filament | a material profile (temps, PA, flow), versioned | slicer MCP (preset store) |
| Spool | one physical roll: colour, grams left, dryness, slot | printer MCP, or Spoolman |
| Printer, Slot | a machine, its state and where spools sit | printer MCP |
| Job | one G-code printed on one printer; queue and history hang off it | printer MCP |
| Outcome | the result and the user's notes, keyed by job | shared store |

Where a change goes:

```mermaid
flowchart LR
    C[a settings change] --> Q1{only this model?}
    Q1 -->|yes| O[project override]
    Q1 -->|no| Q2{keep the old one<br/>in use too?}
    Q2 -->|yes| N[new filament<br/>inherits the original]
    Q2 -->|no| V[new version<br/>of the same filament]
    W[one roll prints badly] --> S[fix the spool<br/>dry it, not the profile]
```

## Two kinds of connection

| | While a session runs | After the session ends |
|---|---|---|
| Example | slice → check → upload | alert at 3 am, phone asks for status |
| Who connects them | the agent, with tool calls | background processes, set up by the agent |
| Interface | MCP tools taking and returning files and metadata | an event contract (below) |

### In a session: the agent passes things along

```mermaid
sequenceDiagram
    actor A as Agent
    participant S as Slicer MCP (headless)
    participant P as Printer MCP
    A->>S: slice(model, presets)
    S-->>A: gcode path + metadata (filaments, temps, PA)
    A->>P: check_gcode(path)
    P-->>A: warnings (slot material, PA, travel)
    A->>P: upload(path, start=True)
```

The MCPs share only plain values: paths and metadata. Neither calls the other.

### After a session: sources, sinks and actions

```mermaid
flowchart LR
    subgraph Printer MCP
        W[watcher] -->|events| E[(event out)]
        Q[read-only actions<br/>status, snapshot]
    end
    subgraph Notification MCP
        K[sink] --> D[delivery<br/>ntfy / Apprise]
        R[replies] --> Q
    end
    E --> K
    D --> Phone((phone))
    Phone -->|button tap| R
```

- **Source** (printer MCP): publishes typed events and lists the read-only actions it answers.
- **Sink** (notification MCP): owns the service, its secrets and its setup (QR code), delivers
  events, and turns the actions into buttons.
- **Actions** are agreed at subscribe time. A message from the phone only picks one by name, so
  it can never run something the source didn't offer.

## The agent's part: wiring once

```mermaid
sequenceDiagram
    actor A as Agent
    participant N as Notification MCP
    participant P as Printer MCP
    A->>N: setup()  (first time: topic + QR)
    A->>N: sink("phone")
    N-->>A: sink address
    A->>P: events()
    P-->>A: print.*, klipper.shutdown, dry.*, ...
    A->>P: subscribe(["print.*", "klipper.shutdown"], sink)
    Note over P,N: from now on, no agent needed
```

## Event

```json
{
  "source": "k2",
  "type": "print.paused",
  "severity": "high",
  "title": "Print paused",
  "text": "filament runout, layer 113/158",
  "image": "<snapshot path or URL>",
  "actions": ["status", "snapshot"]
}
```

First event types: `print.started`, `print.finished`, `print.failed`, `print.paused`,
`layer.first_done`, `heater.off_target`, `klipper.shutdown`, `dry.alert`, `dry.done`.

## Tools

| MCP | Tools |
|---|---|
| Printer | `events()`, `subscribe(types, sink)`, `unsubscribe(sink)`, `subscriptions()` |
| Notification | `setup(channel)`, `channels()`, `sink(channel)`, `test(channel)` |

## Filament settings

Problem: a `.3mf` saves a full copy of every preset it uses, and opening it loads that copy over
the saved preset. A calibration saved to the preset never reaches existing projects, and an old
project quietly brings back old values (the case project came back at 245 °C with PA off).

Design: keep one base preset per filament in a shared store, keep only a project's differences
with the project, and let a headless slicer combine the two on every slice.

```mermaid
flowchart LR
    subgraph Store[Preset store, shared]
        F[filament base<br/>Fiberon PETG-rCF08 @K2]
        M[printer + process]
    end
    subgraph Project
        O[model + preset names<br/>+ overrides]
    end
    Cal[calibration result] -->|save to base| F
    F --> C{headless slicer<br/>base + overrides}
    M --> C
    O --> C
    C --> G[gcode + metadata<br/>which values came from overrides]
    G --> P[Printer MCP<br/>check_gcode]
```

A project names its presets and lists only what it changes:

```json
{
  "model": "rpi4-case-v12.stl",
  "presets": {
    "printer": "Creality K2 0.4 nozzle",
    "process": "0.20mm Standard @K2",
    "filament": ["Fiberon PETG-rCF08 @K2"]
  },
  "overrides": {
    "filament": { "fan_max_speed": 30 },
    "process": { "seam_position": "aligned" }
  }
}
```

Rules:

- A calibration result is a property of the filament, so it goes to the base preset, never to a
  project.
- A project override is for that part only (a fan change for a bridge, a seam choice). If the same
  override shows up in several projects, move it to the base.
- Change a base preset and every project gets the change on its next slice. The store keeps the
  history (a git repo is enough), so an old print can be traced to the values it used.
- The slice metadata says which values came from overrides, so `check_gcode` can show them.
- The OrcaSlicer GUI remains for looking at and arranging models. The headless slice is the one
  that gets printed.

Slicer MCP tools for this:

| Tool | Does |
|---|---|
| `presets(kind)` | lists base presets in the store |
| `preset(name)` | reads one, with what it inherits flattened |
| `save_preset(name, values, note)` | changes a base preset; the note goes into the history |
| `slice(project)` | combines base + overrides and slices |

## Printers

One server runs every printer: a shared core and one driver per printer. Every tool takes a
`printer` argument.

```mermaid
flowchart TB
    Agent((agent)) --> T
    subgraph S[printer MCP]
        T[tools + printers] --> C[core<br/>safety, state, events, watcher<br/>queue, spools, outcomes]
        C --> D1[driver: k2<br/>Moonraker]
        C --> D2[driver: ender<br/>OctoPrint]
    end
    D1 <-->|HTTP + websocket| K2[(Klipper)]
    D2 <-->|HTTP + websocket| O[(OctoPrint)] <-->|serial| M[(Marlin)]
```

Why not one server per printer: each copy repeats the ~30 tools in the agent's context, and the
queue, the watcher and spool stock would have no single home.

### Several printers in one session

```mermaid
flowchart LR
    Call[tool call] --> R{changes a printer?}
    R -->|no| D{printer named?}
    D -->|no, one printer| Only[use the only printer]
    D -->|yes| Go[run]
    Only --> Go
    R -->|yes| N{printer named?}
    N -->|no| X[refuse]
    N -->|yes| F{cancel or pause?}
    F -->|yes| E{expected file<br/>is printing?}
    E -->|no| X
    E -->|yes| Go
    F -->|no| Go
```

- `printers()` lists each printer's model, state, filament, plate and current file.
- The target printer of a G-code comes from the slicer's header, not the file name.
- Every reply and event names its printer.

### Features

```mermaid
mindmap
  root((printer MCP))
    Fleet
      printers, status
      ambient and chamber temp
    Print
      check, upload, start
      print it again
      pause, resume, cancel
      queue and dispatch
    Watch
      first layer, done, failed
      lost connection
      phone alerts
    Bed
      plate clear, set by the user
      camera, timelapse
    Link and power
      connect, baud detect
      printer off vs link down
      power on and off
    Filament
      slots or declared spool
      grams left, load, unload
      drying, moisture
    Maintenance
      PID, mesh, logs
      nozzle clean, firmware
    History
      jobs and outcomes
```

Where the printers differ, a capability decides. A tool is listed once and refused, with the
reason, on a printer without it.

| Capability | K2 | Ender 3 V2 |
|---|---|---|
| `filament_system` (`load`, `unload`, slots) | CFS | no: one spool, M600, declared by the user |
| `pressure_advance` | yes | no |
| `chamber` (`dry`, `moisture_test`), `light`, `nozzle_clean`, `bed_inspect` | yes | no |
| `power` | not needed | smart plug or PSU control |
| `spool_tracking` | CFS or Spoolman | Spoolman |
| `firmware_update` | no | M997 / SD card |
| `bed_mesh`, `pid_tune`, `camera`, `timelapse` | yes | yes |
| `runout_sensor` | yes | if fitted |

Firmware extras (for example Marlin with ProUI) are read from `M115` as capabilities too.

### The driver

```python
class Printer(Protocol):
    def info(self) -> Info: ...  # model, firmware, bed, nozzle, capabilities
    def connection(self) -> Connection: ...
    def connect(self) -> Connection: ...  # detects the serial speed where needed
    def power(self, on: bool) -> None: ...  # `power` capability only
    def state(self) -> State: ...
    def heat(self, heater: str, target: float) -> None: ...
    def move(self, axes: dict[str, float], speed: float) -> None: ...
    def extrude(self, mm: float, speed: float) -> None: ...
    def gcode(self, cmd: str, timeout: float) -> Reply: ...  # escape hatch, filtered
    def upload(self, path: Path) -> File: ...
    def start(self, name: str) -> Job: ...  # also "print it again"
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def cancel(self) -> None: ...
    def snapshot(self) -> bytes: ...
    def files(self) -> list[File]: ...
    def history(self, limit: int) -> list[Job]: ...
    def events(self) -> AsyncIterator[Event]: ...
```

`heat`, `move` and `extrude` are typed calls so the core can apply its rules without parsing G-code.

### State

```mermaid
stateDiagram-v2
    [*] --> offline
    offline --> idle: connected
    idle --> printing: start (plate clear)
    printing --> paused
    paused --> printing
    printing --> idle: done / cancelled
    idle --> busy: homing, mesh, PID, screen routine
    busy --> idle
    idle --> error
    printing --> error
    error --> idle: restart
    idle --> offline: link_down / printer_off / firmware_shutdown
    printing --> offline: link_down / printer_off / firmware_shutdown
```

Besides `state`, `offline_reason` and `busy_reason`, the state carries: `job`, `heaters`,
`environment` (ambient or chamber), `filament` per tool (source: `cfs`, `declared` or `spoolman`),
`plate` (`unknown`, `last_print_on_bed`, `clear`), `position` (true, never made up) and `alerts`.

On OctoPrint the USB chip can be powered by the host, so the port stays visible while the printer
is off: no reply after connect means `printer_off`.

| | Moonraker (Klipper) | OctoPrint (Marlin) |
|---|---|---|
| State | `print_stats` + `idle_timeout` | OctoPrint state + `//action:` lines |
| Connection | `webhooks.state` | `/api/connection`; silence after connect = off |
| Layer | `print_stats.info` | the slicer's layer comments |
| G-code replies | `gcode_store` / websocket | websocket; the driver waits for `ok` |
| Capabilities | loaded Klipper objects | `M115` |
| Busy | `idle_timeout` outside a job | `busy: processing`, or a link timeout |

### Checking a file before it prints

```mermaid
flowchart LR
    G[G-code] --> H{header matches printer<br/>model, bed, nozzle?}
    H -->|no| X[refuse]
    H -->|yes| B{objects fit the bed?}
    B -->|no| X
    B -->|yes| F{filament matches<br/>slot or declared spool?}
    F -->|no| W[warn]
    F -->|yes| T{starts with T0/T1<br/>on one spool?}
    T -->|yes| W
    T -->|no| A{enough filament left?}
    A -->|no| W
    A -->|yes| OK[ok + PA, retraction,<br/>z-hop, brim, size settings]
```

### Safety

- No heat, extrude or move while `busy` with a screen routine.
- Never set or fake a position.
- Cancel and resume only when the user asks.
- A start needs `plate = clear`, set only by the user: old marks on a plate fool the camera.
- Never reconnect serial while a print may be running: opening the port resets a Marlin board.
- `wait` sends progress or returns before 30 minutes, because the client cancels a silent tool.
  Long watches belong to events.

| Driver | Refused in `gcode` |
|---|---|
| Moonraker | `SET_KINEMATIC_POSITION`, `FORCE_MOVE`, `BOX_*` on their own |
| OctoPrint | `G92` on Z, `M502`, `M997` (only through `firmware_update`) |

Long commands (`G28`, `G29`, `M303`) run as jobs, so the tool returns at once.

### Events and configuration

Events carry the printer as `source`; add `connection.lost`, `connection.restored`, `power.off`.

```toml
[printers.k2]
driver = "moonraker"
url = "http://<k2>:7125"

[printers.ender]
driver = "octoprint"
url = "http://<octoprint>"
key_env = "ENDER_OCTOPRINT_KEY"   # the key itself stays in the env file
```

## Decisions

| Question | Decision |
|---|---|
| Sink address | an HTTP URL (one sink for now) |
| Where it runs | a service in the homelab, always on |
| Delivery | ntfy only for now |
| Moonraker's own notifier | not needed for now |
| #20 | merge as is, then move its ntfy code into the notification MCP |
| More than one printer | one server for all printers, a driver per printer, a `printer` argument on every tool (replaces one instance per printer: that repeated the tool list per printer and left no home for the queue, the watcher or spool stock) |
| Printer-only tools | listed once, refused with the reason on a printer without the capability |
| Repo and setting names | rename the repo (for example `printer-mcp`), drop the `K2_` prefix and accept the old names for a while |
| OctoPrint API key | in the env file, one variable per printer, named in the config with `key_env` |

```mermaid
flowchart LR
    subgraph Homelab
        P[Printer MCP service<br/>watcher + actions] -->|POST event| N[Notification MCP service<br/>sink URL]
        N -->|GET action| P
    end
    P <-->|Moonraker| K2[(K2)]
    P <-->|OctoPrint| E[(Ender 3 V2)]
    N <-->|ntfy| Phone((phone))
    Agent[Agent on any computer] -.->|MCP over HTTP| P
    Agent -.->|MCP over HTTP| N
```

## Open questions

1. How the agent reaches homelab services: MCP over HTTP, and with what auth?
2. Where the secrets live in the homelab (the ntfy topic, the printer addresses, the OctoPrint
   keys).
3. User presets only store their changes from a system preset (`inherits`). Does the OrcaSlicer CLI
   resolve that chain when given the system profiles, or must the store keep flattened copies?
4. Where the preset store lives: a git repo the slicer service checks out, or inside the service?
5. How existing `.3mf` projects move over: pull their embedded filament settings out, compare them
   with the base, and keep only the differences as overrides.
6. Spool stock: use Spoolman, or keep our own? Spoolman needs its own service; our own would only
   know what the user tells it and what the CFS reports.
7. How the queue survives a server restart, and whether a queued job may start by itself (it still
   needs the user to confirm the plate is clear).
8. Power control on the OctoPrint printer: which smart plug or PSU control plugin, and whether
   `start` may power the printer on by itself.
