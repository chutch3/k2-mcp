import os

from k2_mcp import config


def test_parse_takes_k2_settings_only():
    text = "# alerts\nexport K2_NTFY='https://ntfy.example/t'\nK2_NTFY_TOKEN = abc\nPATH=/evil\nnot a line\n"
    assert config.parse(text) == {"K2_NTFY": "https://ntfy.example/t", "K2_NTFY_TOKEN": "abc"}


def test_private_file_loads_without_overriding(tmp_path, monkeypatch):
    env = tmp_path / "env"
    env.write_text("K2_NTFY=https://ntfy.example/from-file\nK2_HOST=192.0.2.1\n")
    env.chmod(0o600)
    monkeypatch.setenv("K2_HOST", "192.0.2.9")
    monkeypatch.delenv("K2_NTFY", raising=False)
    assert config.load_env(env) == {"K2_NTFY": "https://ntfy.example/from-file"}
    assert os.environ["K2_HOST"] == "192.0.2.9" and config.problem is None


def test_file_others_can_read_is_ignored(tmp_path, monkeypatch):
    env = tmp_path / "env"
    env.write_text("K2_NTFY=https://ntfy.example/t\n")
    env.chmod(0o644)
    monkeypatch.delenv("K2_NTFY", raising=False)
    assert config.load_env(env) == {}
    assert "K2_NTFY" not in os.environ
    assert config.problem and "chmod 600" in config.problem


def test_missing_file_is_fine(tmp_path):
    assert config.load_env(tmp_path / "nope") == {} and config.problem is None


def test_parse_handles_comments_quotes_bom_and_tab_export():
    text = (
        "﻿K2_HOST=192.0.2.1 # printer\n"
        'K2_NTFY="https://ntfy.example/t" # mine\n'
        "export\tK2_NTFY_TOKEN=tok\n"
        "K2_A=x=y\r\n"
        'K2_B="unbalanced\n'
    )
    assert config.parse(text) == {
        "K2_HOST": "192.0.2.1",
        "K2_NTFY": "https://ntfy.example/t",
        "K2_NTFY_TOKEN": "tok",
        "K2_A": "x=y",
        "K2_B": "unbalanced",
    }


def test_directory_in_place_of_the_file_is_ignored(tmp_path):
    (tmp_path / "env").mkdir()
    assert config.load_env(tmp_path / "env") == {}


def test_env_is_restored_between_tests():
    assert "K2_NTFY" not in os.environ
