"""k2-mcp snap: look at the K2 camera from a terminal.

  k2-mcp snap                 # colour preview right in the terminal (half-block characters)
  k2-mcp snap --zoom 2        # same, cropped 2x around the bed centre (--cx/--cy to move)
  k2-mcp snap --open          # save a JPEG and open it in the desktop image viewer
  k2-mcp snap --live          # open the live video in the browser (go2rtc page, localhost only)

Inside Claude Code, prefix with "!" to run it in the session:
  ! uv run --directory /path/to/k2-mcp k2-mcp snap
"""

import argparse
import asyncio
import io
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image

from k2_mcp import server


def half_blocks(img: Image.Image, cols: int) -> str:
    """Render with '▀': each character cell shows two vertical pixels in 24-bit colour."""
    rows = max(1, round(img.height * cols / img.width / 2))  # note: terminal cells are ~2:1 tall
    img = img.convert("RGB").resize((cols, rows * 2), Image.Resampling.LANCZOS)
    data = img.tobytes()

    def rgb(x: int, y: int) -> tuple[int, int, int]:
        i = (y * cols + x) * 3
        return data[i], data[i + 1], data[i + 2]

    out = []
    for y in range(0, rows * 2, 2):
        line = []
        for x in range(cols):
            (r1, g1, b1), (r2, g2, b2) = rgb(x, y), rgb(x, y + 1)
            line.append(f"\x1b[38;2;{r1};{g1};{b1}m\x1b[48;2;{r2};{g2};{b2}m▀")
        out.append("".join(line) + "\x1b[0m")
    return "\n".join(out)


async def grab(args) -> Image.Image | str:
    res = await server.snapshot(max_width=1280, zoom=args.zoom, cx=args.cx, cy=args.cy)
    if isinstance(res, str):
        return res
    if not res.data:
        return "camera returned an empty image"
    return Image.open(io.BytesIO(res.data))


async def ensure_bridge() -> bool:
    if await server._go2rtc_up():
        return True
    res = await server._grab_frame(320)  # note: starts the bridge as a side effect
    return not isinstance(res, str)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="k2-mcp snap", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--zoom", type=float, default=1.0)
    p.add_argument("--cx", type=float, default=0.5)
    p.add_argument("--cy", type=float, default=0.5)
    p.add_argument(
        "--cols", type=int, default=0, help="preview width in characters (default: terminal width)"
    )
    g = p.add_mutually_exclusive_group()
    g.add_argument("--open", action="store_true", help="save a JPEG and open it in the image viewer")
    g.add_argument("--live", action="store_true", help="open the live stream in the browser")
    g.add_argument("--save", metavar="PATH", help="just save the JPEG to PATH")
    args = p.parse_args(argv)

    if args.live:
        if not asyncio.run(ensure_bridge()):
            sys.exit("camera bridge didn't start")
        url = f"{server.GO2RTC}/stream.html?src=k2"
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"live view: {url}")
        return

    img = asyncio.run(grab(args))
    if isinstance(img, str):
        sys.exit(img)

    if args.open or args.save:
        path = Path(args.save or f"~/Pictures/k2/{time.strftime('%Y%m%d_%H%M%S')}.jpg").expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        img.save(path, "JPEG", quality=90)
        print(path)
        if args.open:
            subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return

    cols = args.cols or min(shutil.get_terminal_size((100, 30)).columns, 160)
    print(half_blocks(img, cols))
    print(time.strftime("K2 camera %H:%M:%S"))


if __name__ == "__main__":
    main()
