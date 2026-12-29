"""k2-mcp: one command for the MCP server and its helpers.

  k2-mcp                  # run the MCP server (what agents start; same as `k2-mcp serve`)
  k2-mcp status           # the printer's progress in one line, for status bars
  k2-mcp watch            # stream print events, optionally to your phone
  k2-mcp snap             # look at the camera from a terminal
  k2-mcp ntfy-setup       # make the phone alert topic and show it as a QR code
  k2-mcp dry              # dry a filament spool on the heated bed

`k2-mcp <command> --help` explains each one.
"""

import sys
from collections.abc import Callable


def _serve(argv: list[str]) -> None:
    from k2_mcp import server

    if argv:
        sys.exit(f"k2-mcp serve takes no options (got {' '.join(argv)})")
    server.main()


def _status(argv: list[str]) -> None:
    from k2_mcp import status

    status.main(argv)


def _watch(argv: list[str]) -> None:
    from k2_mcp import watch

    watch.main(argv)


def _snap(argv: list[str]) -> None:
    from k2_mcp import snap

    snap.main(argv)


def _ntfy_setup(argv: list[str]) -> None:
    from k2_mcp import ntfysetup

    ntfysetup.main(argv)


def _dry(argv: list[str]) -> None:
    from k2_mcp import dry

    dry.main(argv)


# note: each command imports its module only when run, so `k2-mcp status` stays quick
COMMANDS: dict[str, Callable[[list[str]], None]] = {
    "serve": _serve,
    "status": _status,
    "watch": _watch,
    "snap": _snap,
    "ntfy-setup": _ntfy_setup,
    "dry": _dry,
}


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        return _serve([])
    cmd, rest = args[0], args[1:]
    if cmd in ("-h", "--help", "help"):
        sys.stdout.write(__doc__ or "")
        return None
    if cmd not in COMMANDS:
        sys.exit(f"k2-mcp: unknown command {cmd!r}; try one of {', '.join(COMMANDS)} (k2-mcp --help)")
    return COMMANDS[cmd](rest)
