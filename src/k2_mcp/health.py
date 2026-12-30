"""The printer's own computer: memory and uptime from Moonraker's /machine/proc_stats."""

LOW_MB, LOW_SHARE = 80, 0.15  # note: the K2 has ~500 MB; at 49 MB free it froze mid-print


def host_line(proc: dict) -> str | None:
    """'printer computer: 309/488 MB free, up 16.6 h', with a warning when memory is low."""
    mem = proc.get("system_memory") or {}
    total, free = mem.get("total"), mem.get("available")
    if not total or free is None:
        return None
    up_h = (proc.get("system_uptime") or 0) / 3600
    line = f"printer computer: {free // 1024}/{total // 1024} MB free, up {up_h:.1f} h"
    if free / 1024 < LOW_MB or free / total < LOW_SHARE:
        line += (
            " — memory is low, which can freeze the printer mid-print (moves stall, the boards shut"
            " down); turning the printer off and on frees it"
        )
    return line
