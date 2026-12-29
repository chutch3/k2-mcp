import asyncio
import json
import time

import httpx
import pytest

from k2_mcp import notify
from k2_mcp.notify import Ntfy, command

ALERT = "https://ntfy.example/alert-secret"


def test_command_words():
    assert command("status") == "status"
    assert command("  Snapshot please ") == "snapshot"
    assert command("photo") == "snapshot"
    assert command("help") == command("?") == "help"
    assert command("cancel") is None  # note: other messages in the topic get no reply
    assert command("   ") is None


def test_buttons_publish_to_the_same_topic():
    a = Ntfy(ALERT).actions()
    assert f"http, Status, {ALERT}, headers.Priority=1, body=status" in a
    assert f"http, Snapshot, {ALERT}, headers.Priority=1, body=snapshot" in a


def test_redact_hides_the_topic():
    assert "secret" not in Ntfy(ALERT).redact(f"failed {ALERT}/json (alert-secret)")


def _mock(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def test_send_adds_buttons_and_says_when_the_photo_failed(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, request=request, json={"id": "own1"})

    _mock(monkeypatch, handler)
    n = Ntfy(ALERT)

    async def no_photo():
        return None

    monkeypatch.setattr(n, "_snapshot", no_photo)
    assert asyncio.run(n.send("t", "m", 3, "x", photo=True)) is None
    q = seen[0].url.params
    assert "body=snapshot" in q["actions"] and "camera didn't answer" in q["message"] and q["title"] == "t"
    assert list(n.sent_ids) == ["own1"]  # note: so the listener never answers its own message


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
    n = Ntfy(ALERT)
    sent = _answers(monkeypatch, n)
    asyncio.run(n.answer(_msg("snapshot")))
    asyncio.run(n.answer(_msg("status")))  # note: within COMMAND_GAP_S, so dropped
    assert sent == [("K2: snapshot", "printing 40%", True)]
    n.answered -= notify.COMMAND_GAP_S
    asyncio.run(n.answer(_msg("status")))
    assert sent[-1] == ("K2: status", "printing 40%", False)


def test_answer_skips_stale_own_and_other_messages_and_helps(monkeypatch):
    n = Ntfy(ALERT)
    sent = _answers(monkeypatch, n)
    n.sent_ids.append("mine")
    asyncio.run(n.answer(_msg("status", time=int(time.time()) - notify.STALE_S - 5)))
    asyncio.run(n.answer(_msg("status", title="K2: status")))
    asyncio.run(n.answer(_msg("status", id="mine")))
    asyncio.run(n.answer(_msg("print complete")))
    assert sent == []
    asyncio.run(n.answer(_msg("help")))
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
    n = Ntfy(ALERT)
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
    assert str(calls[0].url) == f"{ALERT}/json"  # note: ntfy rejects since=now
    assert calls[1].url.params["since"] == "z9"  # note: reconnects pick up after the last message
