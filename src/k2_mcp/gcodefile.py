"""Find where layers start inside a G-code file on the printer.

The K2 doesn't report layer numbers (print_stats.info.current_layer is null) and nozzle
height is unreliable during its start routine (purge/wipe at various Z, z-hops), so the
first layer is judged by file position: it's done once the printer has read past the
second ';LAYER_CHANGE' marker OrcaSlicer writes.
"""

import httpx

CHUNK = 512 * 1024
MAX_SCAN = 24 * 1024 * 1024
MARKER = b"\n;LAYER_CHANGE"


async def layer_offset(base_url: str, filename: str, layer: int = 2) -> int | None:
    """Byte offset where `layer` (1-based) starts, or None if not found in the first MAX_SCAN bytes."""
    seen, pos, tail = 0, 0, b""
    async with httpx.AsyncClient(timeout=30) as c:
        while pos < MAX_SCAN:
            try:
                r = await c.get(
                    f"{base_url}/server/files/gcodes/{filename}",
                    headers={"Range": f"bytes={pos}-{pos + CHUNK - 1}"},
                )
            except httpx.HTTPError:
                return None
            if r.status_code not in (200, 206) or not r.content:
                return None
            buf = tail + r.content
            start = pos - len(tail)
            i = 0
            while (i := buf.find(MARKER, i)) != -1:
                seen += 1
                if seen == layer:
                    return start + i
                i += len(MARKER)
            tail = buf[-len(MARKER) :]
            pos += len(r.content)
            if len(r.content) < CHUNK or r.status_code == 200:
                return None
    return None
