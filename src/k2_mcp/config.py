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


def _value(raw: str) -> str:
    """A value as a shell would read it: quotes removed, a trailing ' # comment' dropped."""
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        end = raw.find(raw[0], 1)
        if end > 0:
            return raw[1:end]
        return raw[1:]
    cut = raw.find(" #")
    cut = min((i for i in (cut, raw.find("\t#")) if i >= 0), default=-1)
    return (raw[:cut] if cut >= 0 else raw).strip()


def parse(text: str) -> dict[str, str]:
    out = {}
    for raw in text.removeprefix("\ufeff").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export") and key[6:7].isspace():
            key = key[6:].strip()
        if key.startswith("K2_"):
            out[key] = _value(value)
    return out


def load_env(path: Path = ENV_FILE) -> dict[str, str]:
    """Put the file's K2_* settings into os.environ (without overriding) and return what it set."""
    global problem
    problem = None
    # important: check the permissions of the file actually opened (fstat), not of the path, so it
    # can't be swapped between the check and the read
    try:
        with path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                problem = f"ignored {path}: it isn't a regular file"
                return {}
            if os.name == "posix":
                if st.st_uid != os.getuid():
                    problem = f"ignored {path}: it belongs to another user"
                    return {}
                if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                    problem = f"ignored {path}: other users can read it (run: chmod 600 {path})"
                    return {}
            values = parse(fh.read().decode("utf-8", errors="replace"))
    except FileNotFoundError:
        return {}
    except OSError as e:
        problem = f"can't read {path}: {e}"
        return {}
    added = {k: v for k, v in values.items() if not os.environ.get(k, "").strip()}
    os.environ.update(added)
    return added
