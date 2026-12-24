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
