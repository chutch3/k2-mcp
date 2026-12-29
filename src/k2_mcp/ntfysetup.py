"""k2-mcp ntfy-setup: make the ntfy topic for phone alerts and show it as a QR code to scan.

  k2-mcp ntfy-setup                 # first time: a new topic; after that: the same topic again
  k2-mcp ntfy-setup --new           # replace it with a new random topic
  k2-mcp ntfy-setup --server https://ntfy.example.com   # a self-hosted server
  k2-mcp ntfy-setup --terminal      # draw the QR code in this terminal instead of an image

The topic goes into the private settings file (~/.config/k2-mcp/env, mode 600) as K2_NTFY. It
carries everything: alerts, their Status and Snapshot buttons, the replies, and status or
snapshot typed in the app. On the public server a topic's name is its only protection, so this
never prints it: the QR code is saved to a private image and opened in your image viewer, or drawn
with --terminal only when the output is a terminal. Scan it with the ntfy Android app's camera, or
any QR scanner, to subscribe; run it again to show the same code for another phone.
"""

import argparse
import contextlib
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from k2_mcp import config

DEFAULT_SERVER = "https://ntfy.sh"
TOPIC_BYTES = 16  # note: 128 random bits, far beyond guessing
ALERTS = "K2_NTFY"
OLD_KEYS = ("K2_NTFY_COMMANDS",)  # note: an earlier second topic for commands, now unused
IMAGE_NAME = "ntfy-qr.png"


def new_topic() -> str:
    """A random topic name; ntfy allows letters, digits, - and _ (token_urlsafe uses only those)."""
    return "k2-" + secrets.token_urlsafe(TOPIC_BYTES)


def app_link(url: str) -> str:
    """The ntfy:// link that opens the Android app's subscribe screen for a topic URL."""
    u = urlsplit(url)
    link = f"ntfy://{u.netloc}{u.path.rstrip('/')}"
    return link + ("?secure=false" if u.scheme == "http" else "")


def update_env(path: Path, values: dict[str, str], drop: tuple[str, ...] = ()) -> None:
    """Set KEY=value lines in the env file and remove the drop keys, keeping every other line,
    written privately (mode 600)."""
    old = path.read_text().splitlines() if path.exists() else []
    out, done = [], set()
    for line in old:
        key = line.split("=", 1)[0].strip().removeprefix("export").strip() if "=" in line else ""
        if key in drop:
            continue
        if key in values:
            if key not in done:
                out.append(f"{key}={values[key]}")
                done.add(key)
            continue
        out.append(line)
    out += [f"{k}={v}" for k, v in values.items() if k not in done]
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # important: write a private temp file and rename it over the old one, so the topics are never
    # readable by others, not even for a moment
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env-")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join(out) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def plan(current: dict[str, str], server: str | None, new: bool) -> tuple[dict[str, str], list[str]]:
    """The topic URL to use and a note saying what happened (without the topic)."""
    url = "" if new else current.get(ALERTS, "")
    if url:
        return {ALERTS: url}, ["topic: kept the one already set"]
    base = (server or DEFAULT_SERVER).rstrip("/")
    return {ALERTS: f"{base}/{new_topic()}"}, ["topic: new"]


def _qr(data: str):
    import qrcode

    q = qrcode.QRCode(box_size=8, border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    q.add_data(data)
    q.make(fit=True)
    return q


def image(url: str):
    """The QR code with a label and the URL under it (to type in if a scan fails)."""
    from PIL import Image, ImageDraw

    code = _qr(app_link(url)).make_image().get_image().convert("RGB")
    pad, text_h = 24, 44
    sheet = Image.new(
        "RGB", (max(code.width, 8 * len(url)) + pad * 2, code.height + text_h + pad * 2), "white"
    )
    draw = ImageDraw.Draw(sheet)
    sheet.paste(code, (pad, pad))
    draw.text((pad, pad + code.height + 6), "K2 alerts: scan with the ntfy app to subscribe", fill="black")
    draw.text((pad, pad + code.height + 24), url, fill="black")
    return sheet


def save_image(sheet, path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "wb") as fh:
        sheet.save(fh, format="PNG")


def open_image(path: Path) -> bool:
    """Open the image in the desktop's viewer; False when there is none."""
    opener = shutil.which("xdg-open") or shutil.which("open")
    if not opener:
        return False
    subprocess.Popen([opener, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


def draw_terminal(url: str) -> None:
    print("K2 alerts: scan with the ntfy app to subscribe")
    _qr(app_link(url)).print_ascii(out=sys.stdout, invert=True)


def _current(env_file: Path) -> dict[str, str]:
    return config.parse(env_file.read_text()) if env_file.exists() else {}


def setup(env_file: Path, server: str | None = None, new: bool = False) -> tuple[dict[str, str], str]:
    """Make the topic if there is none (or new is set), save it and open its QR code on this
    computer's screen. Returns the setting (for the caller's own use, never to print) and a report
    without the topic."""
    urls, notes = plan(_current(env_file), server, new)
    # note: draw the code before saving, so a failure leaves the settings file as it was
    sheet = image(urls[ALERTS])
    update_env(env_file, urls, OLD_KEYS)
    path = env_file.parent / IMAGE_NAME
    save_image(sheet, path)
    shown = open_image(path)
    notes += [
        f"saved to {env_file} (only you can read it)",
        f"QR code: {path}"
        + (" (opened on this computer's screen)" if shown else " (no image viewer found: open it)"),
        f"scan it with the ntfy app to subscribe, then delete the image: rm {path}",
    ]
    return urls, "\n".join(notes)


def main(argv: list[str] | None = None, env_file: Path | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="k2-mcp ntfy-setup", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--new", action="store_true", help="replace the topic with a new random one")
    p.add_argument(
        "--server", help=f"ntfy server for new topics (default: the current one, else {DEFAULT_SERVER})"
    )
    p.add_argument("--terminal", action="store_true", help="draw the QR code here (needs a terminal)")
    args = p.parse_args(argv)
    if args.server and urlsplit(args.server).scheme not in ("http", "https"):
        sys.exit("--server must start with https:// (or http://)")
    if args.terminal and not sys.stdout.isatty():
        # important: the code holds the topic, so never write them where a log or an agent reads them
        sys.exit("--terminal draws the code only on a terminal, so the topic can't end up in a log")
    env_file = env_file or config.ENV_FILE
    if args.terminal:
        urls, notes = plan(_current(env_file), args.server, args.new)
        update_env(env_file, urls, OLD_KEYS)
        print("\n".join([*notes, f"saved to {env_file} (only you can read it)"]))
        draw_terminal(urls[ALERTS])
    else:
        print(setup(env_file, args.server, args.new)[1])
    if args.new:
        print("restart phone alerts (alerts off, then on) for a running watcher to use the new topic")
