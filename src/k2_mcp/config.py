"""Settings from a private file, so secrets such as the ntfy topic never sit in a command line.

~/.config/k2-mcp/env (or $K2_CONFIG_DIR/env) holds KEY=VALUE lines for K2_* variables, e.g.
K2_NTFY=https://ntfy.sh/your-topic. Variables already in the environment win. The file is
ignored unless only its owner can read it (chmod 600), since the topic is the only protection.
"""

import os
import stat
from pathlib import Path

ENV_FILE = Path(os.environ.get("K2_CONFIG_DIR", "~/.config/k2-mcp")).expanduser() / "env"
problem: str | None = None
"""Why the env file was ignored, for tools to explain a missing setting; None when it loaded or is absent."""


def parse(text: str) -> dict[str, str]:
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key.startswith("K2_"):
            out[key] = value
    return out


def load_env(path: Path = ENV_FILE) -> dict[str, str]:
    """Put the file's K2_* settings into os.environ (without overriding) and return what it set."""
    global problem
    problem = None
    try:
        st = path.stat()
    except FileNotFoundError:
        return {}
    except OSError as e:
        problem = f"can't read {path}: {e}"
        return {}
    if os.name == "posix":
        if st.st_uid != os.getuid():
            problem = f"ignored {path}: it belongs to another user"
            return {}
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            problem = f"ignored {path}: other users can read it (run: chmod 600 {path})"
            return {}
    try:
        values = parse(path.read_text())
    except OSError as e:
        problem = f"can't read {path}: {e}"
        return {}
    added = {k: v for k, v in values.items() if not os.environ.get(k, "").strip()}
    os.environ.update(added)
    return added
