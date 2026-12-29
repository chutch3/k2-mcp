"""k2-mcp ntfy-setup: make the ntfy topics for phone alerts and show them as QR codes to scan.

  k2-mcp ntfy-setup                 # keep a topic already set, make the missing ones
  k2-mcp ntfy-setup --new           # replace both with new random topics
  k2-mcp ntfy-setup --server https://ntfy.example.com   # a self-hosted server
  k2-mcp ntfy-setup --terminal      # draw the QR codes in this terminal instead of an image

The topics go into the private settings file (~/.config/k2-mcp/env, mode 600) as K2_NTFY
(alerts and replies) and K2_NTFY_COMMANDS (status and snapshot commands). On the public server a
topic's name is its only protection, so this never prints them: the QR codes are saved to a
private image and opened in your image viewer, or drawn with --terminal only when the output is
a terminal. Scan the alerts code with the ntfy Android app's camera, or any QR scanner, to
subscribe. The commands code is optional: the Status and Snapshot buttons work without it.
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
ALERTS, COMMANDS = "K2_NTFY", "K2_NTFY_COMMANDS"
IMAGE_NAME = "ntfy-qr.png"


def new_topic() -> str:
    """A random topic name; ntfy allows letters, digits, - and _ (token_urlsafe uses only those)."""
    return "k2-" + secrets.token_urlsafe(TOPIC_BYTES)


def app_link(url: str) -> str:
    """The ntfy:// link that opens the Android app's subscribe screen for a topic URL."""
    u = urlsplit(url)
    link = f"ntfy://{u.netloc}{u.path.rstrip('/')}"
    return link + ("?secure=false" if u.scheme == "http" else "")


def update_env(path: Path, values: dict[str, str]) -> None:
    """Set KEY=value lines in the env file, keeping every other line, written privately (mode 600)."""
    old = path.read_text().splitlines() if path.exists() else []
    out, done = [], set()
    for line in old:
        key = line.split("=", 1)[0].strip().removeprefix("export").strip() if "=" in line else ""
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
    """The topic URLs to use and a line per topic saying what happened (without the topic)."""
    alerts = "" if new else current.get(ALERTS, "")
    base = (server or (alerts.rsplit("/", 1)[0] if alerts else DEFAULT_SERVER)).rstrip("/")
    commands = "" if new else current.get(COMMANDS, "")
    notes = []
    if alerts:
        notes.append("alerts: kept the topic already set")
    else:
        alerts = f"{base}/{new_topic()}"
        notes.append("alerts: new topic")
    if commands and commands != alerts:
        notes.append("commands: kept the topic already set")
    else:
        commands = f"{base}/{new_topic()}"
        notes.append("commands: new topic")
    return {ALERTS: alerts, COMMANDS: commands}, notes


def _qr(data: str):
    import qrcode

    q = qrcode.QRCode(box_size=8, border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    q.add_data(data)
    q.make(fit=True)
    return q


def image(urls: dict[str, str]):
    """One picture with both QR codes, each with its label and URL (to type in if a scan fails)."""
    from PIL import Image, ImageDraw

    parts = [
        ("1. Alerts: scan to subscribe", urls[ALERTS]),
        ("2. Commands (optional): only to type status or snapshot", urls[COMMANDS]),
    ]
    codes = [_qr(app_link(url)).make_image().get_image().convert("RGB") for _, url in parts]
    side, pad, text_h = max(c.width for c in codes), 24, 44
    sheet = Image.new("RGB", (side * 2 + pad * 3, side + text_h + pad * 2), "white")
    draw = ImageDraw.Draw(sheet)
    for i, ((label, url), code) in enumerate(zip(parts, codes, strict=True)):
        x = pad + i * (side + pad)
        sheet.paste(code, (x, pad))
        draw.text((x, pad + side + 6), label, fill="black")
        draw.text((x, pad + side + 24), url, fill="black")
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


def draw_terminal(urls: dict[str, str]) -> None:
    for label, key in (("Alerts: scan to subscribe", ALERTS), ("Commands (optional)", COMMANDS)):
        print(label)
        _qr(app_link(urls[key])).print_ascii(out=sys.stdout, invert=True)


def _current(env_file: Path) -> dict[str, str]:
    return config.parse(env_file.read_text()) if env_file.exists() else {}


def setup(env_file: Path, server: str | None = None, new: bool = False) -> tuple[dict[str, str], str]:
    """Make the missing topics, save them and open their QR codes on this computer's screen.
    Returns the topic URLs (for the caller's own use, never to print) and a report without them."""
    urls, notes = plan(_current(env_file), server, new)
    # note: draw the codes before saving, so a failure leaves the settings file as it was
    sheet = image(urls)
    update_env(env_file, urls)
    path = env_file.parent / IMAGE_NAME
    save_image(sheet, path)
    shown = open_image(path)
    notes += [
        f"saved to {env_file} (only you can read it)",
        f"QR codes: {path}"
        + (" (opened on this computer's screen)" if shown else " (no image viewer found: open it)"),
        f"scan the alerts code with the phone's camera to subscribe, then delete the image: rm {path}",
    ]
    return urls, "\n".join(notes)


def main(argv: list[str] | None = None, env_file: Path | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="k2-mcp ntfy-setup", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--new", action="store_true", help="replace both topics with new random ones")
    p.add_argument(
        "--server", help=f"ntfy server for new topics (default: the current one, else {DEFAULT_SERVER})"
    )
    p.add_argument("--terminal", action="store_true", help="draw the QR codes here (needs a terminal)")
    args = p.parse_args(argv)
    if args.server and urlsplit(args.server).scheme not in ("http", "https"):
        sys.exit("--server must start with https:// (or http://)")
    if args.terminal and not sys.stdout.isatty():
        # important: the codes hold the topics, so never write them where a log or an agent reads them
        sys.exit("--terminal draws the codes only on a terminal, so the topics can't end up in a log")
    env_file = env_file or config.ENV_FILE
    if args.terminal:
        urls, notes = plan(_current(env_file), args.server, args.new)
        update_env(env_file, urls)
        print("\n".join([*notes, f"saved to {env_file} (only you can read it)"]))
        draw_terminal(urls)
    else:
        print(setup(env_file, args.server, args.new)[1])
    print("restart phone alerts (alerts off, then on) for a running watcher to use new topics")
