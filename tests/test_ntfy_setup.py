import re
import stat

import pytest

from k2_mcp import config, ntfysetup
from k2_mcp.ntfysetup import ALERTS, app_link, new_topic, plan, update_env


def test_topics_are_random_and_valid():
    a, b = new_topic(), new_topic()
    assert a != b
    assert re.fullmatch(r"k2-[A-Za-z0-9_-]{20,}", a)
    assert len(a) <= 64  # note: ntfy's topic length limit


def test_app_link():
    assert app_link("https://ntfy.sh/k2-abc") == "ntfy://ntfy.sh/k2-abc"
    assert app_link("http://ntfy.example:8080/k2-abc/") == "ntfy://ntfy.example:8080/k2-abc?secure=false"


def test_plan_makes_one_topic_then_reuses_it():
    urls, notes = plan({}, None, new=False)
    assert set(urls) == {ALERTS} and urls[ALERTS].startswith("https://ntfy.sh/k2-")
    assert notes == ["topic: new"]
    again, notes = plan(urls, None, new=False)
    assert again == urls and notes == ["topic: kept the one already set"]


def test_plan_new_replaces_the_topic_on_the_chosen_server():
    urls, _ = plan({ALERTS: "https://ntfy.example/old"}, "https://ntfy.example/", new=True)
    assert urls[ALERTS].startswith("https://ntfy.example/k2-") and not urls[ALERTS].endswith("/old")


def test_update_env_keeps_other_lines_drops_old_keys_and_is_private(tmp_path):
    env = tmp_path / "cfg" / "env"
    env.parent.mkdir()
    env.write_text(
        "# mine\nK2_HOST=printer.local\nexport K2_NTFY=https://ntfy.sh/old\nK2_NTFY=dup\nK2_NTFY_COMMANDS=x\n"
    )
    update_env(env, {ALERTS: "https://ntfy.sh/new"}, ntfysetup.OLD_KEYS)
    assert env.read_text() == "# mine\nK2_HOST=printer.local\nK2_NTFY=https://ntfy.sh/new\n"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_main_saves_one_topic_and_an_image_without_printing_it(tmp_path, monkeypatch, capsys):
    env = tmp_path / "env"
    env.write_text("K2_NTFY_COMMANDS=https://ntfy.sh/k2-oldcommands\n")
    opened = []
    monkeypatch.setattr(ntfysetup, "open_image", lambda p: opened.append(p) or True)
    ntfysetup.main([], env_file=env)
    out = capsys.readouterr().out
    urls = config.parse(env.read_text())
    assert set(urls) == {ALERTS}
    assert urls[ALERTS].rsplit("/", 1)[1] not in out
    png = tmp_path / ntfysetup.IMAGE_NAME
    assert opened == [png] and png.read_bytes()[:4] == b"\x89PNG"
    assert stat.S_IMODE(png.stat().st_mode) == 0o600
    ntfysetup.main([], env_file=env)  # note: a second run shows the same topic again
    assert config.parse(env.read_text()) == urls and opened == [png, png]


def test_terminal_refused_when_output_is_not_a_terminal(tmp_path):
    with pytest.raises(SystemExit, match="only on a terminal"):
        ntfysetup.main(["--terminal"], env_file=tmp_path / "env")
    assert not (tmp_path / "env").exists()


def test_server_must_be_a_url(tmp_path):
    with pytest.raises(SystemExit, match="--server"):
        ntfysetup.main(["--server", "ntfy.sh"], env_file=tmp_path / "env")


def test_alerts_setup_reports_without_topics_and_uses_them_at_once(tmp_path, monkeypatch):
    import asyncio

    from k2_mcp import server

    env = tmp_path / "env"
    monkeypatch.setattr(config, "ENV_FILE", env)
    monkeypatch.setattr(ntfysetup, "open_image", lambda p: True)
    monkeypatch.delenv("K2_NTFY", raising=False)
    out = asyncio.run(server.alerts("setup"))
    urls = config.parse(env.read_text())
    assert "topic: new" in out and "opened on this computer's screen" in out
    for url in urls.values():
        assert url.rsplit("/", 1)[1] not in out
    assert ntfysetup.os.environ[ALERTS] == urls[ALERTS]
    assert server.alerts.__doc__ and "K2_NTFY_COMMANDS" not in env.read_text()
