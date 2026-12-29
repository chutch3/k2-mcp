import asyncio
import json
import time

import httpx
import pytest

from k2_mcp import notify
from k2_mcp.notify import Ntfy, command

ALERT, CMD = "https://ntfy.example/alert-secret", "https://ntfy.example/cmd-secret"


def test_command_words():
    assert command("status") == "status"
    assert command("  Snapshot please ") == "snapshot"
    assert command("photo") == "snapshot"
    assert command("cancel") == "help"
    assert command("   ") is None


def test_from_env_reads_the_command_topic(monkeypatch):
    monkeypatch.setenv("K2_NTFY", ALERT)
    monkeypatch.setenv("K2_NTFY_COMMANDS", CMD)
    n = Ntfy.from_env(None)
    assert n is not None and n.commands == CMD


def test_buttons_only_with_a_command_topic():
    assert Ntfy(ALERT).actions() == ""
    a = Ntfy(ALERT, commands=CMD).actions()
    assert f"http, Status, {CMD}, body=status" in a and f"http, Snapshot, {CMD}, body=snapshot" in a


def test_one_topic_for_both_turns_commands_off():
    assert Ntfy(ALERT, commands=ALERT + "/").commands == ""


def test_redact_hides_both_topics():
    n = Ntfy(ALERT, commands=CMD)
    out = n.redact(f"failed {CMD}/json and {ALERT} (cmd-secret)")
    assert "secret" not in out


def _mock(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_send_adds_buttons_and_says_when_the_photo_failed(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, request=request)

    _mock(monkeypatch, handler)
    n = Ntfy(ALERT, commands=CMD)

    async def no_photo():
        return None

    monkeypatch.setattr(n, "_snapshot", no_photo)
    assert asyncio.run(n.send("t", "m", 3, "x", photo=True)) is None
    q = seen[0].url.params
    assert "body=snapshot" in q["actions"] and "camera didn't answer" in q["message"]


def _answers(monkeypatch, n):
    sent = []

    async def send(title, message, priority, tag, photo=False):
        sent.append((title, message, photo))

    async def status():
        return "printing 40%"

    monkeypatch.setattr(n, "send", send)
    monkeypatch.setattr(n, "_status", status)
    return sent


def _msg(text, **kw):
    return {"event": "message", "id": "a1", "time": int(time.time()), "message": text, **kw}


def test_answer_replies_and_rate_limits(monkeypatch):
    n = Ntfy(ALERT, commands=CMD)
    sent = _answers(monkeypatch, n)
    asyncio.run(n.answer(_msg("snapshot")))
    asyncio.run(n.answer(_msg("status")))  # note: within COMMAND_GAP_S, so dropped
    assert sent == [("K2: snapshot", "printing 40%", True)]
    n.answered -= notify.COMMAND_GAP_S
    asyncio.run(n.answer(_msg("status")))
    assert sent[-1] == ("K2: status", "printing 40%", False)


def test_answer_skips_stale_titled_and_unknown_gets_help(monkeypatch):
    n = Ntfy(ALERT, commands=CMD)
    sent = _answers(monkeypatch, n)
    asyncio.run(n.answer(_msg("status", time=int(time.time()) - notify.STALE_S - 5)))
    asyncio.run(n.answer(_msg("status", title="K2: status")))
    assert sent == []
    asyncio.run(n.answer(_msg("pause")))
    assert sent[0][0] == "K2: commands" and "status" in sent[0][1]


class _Stop(Exception):
    pass


def test_listen_streams_messages_and_retries(monkeypatch):
    lines = [{"event": "open"}, {"event": "keepalive"}, _msg("status", id="z9")]
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, request=request, text="\n".join(json.dumps(x) for x in lines) + "\n")

    _mock(monkeypatch, handler)
    n = Ntfy(ALERT, commands=CMD)
    got = []

    async def answer(msg):
        got.append(msg["message"])

    async def sleep(_):
        if len(calls) > 1:
            raise _Stop

    monkeypatch.setattr(n, "answer", answer)
    monkeypatch.setattr(notify.asyncio, "sleep", sleep)
    with pytest.raises(_Stop):
        asyncio.run(n.listen())
    assert got == ["status", "status"]
    assert str(calls[0].url) == f"{CMD}/json"  # note: ntfy rejects since=now
    assert calls[1].url.params["since"] == "z9"  # note: reconnects pick up after the last message
