import asyncio

import httpx

from k2_mcp.notify import Ntfy


def test_failed_send_never_shows_the_topic(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, request=request)

    real = httpx.AsyncClient

    def client(**kw):
        return real(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    err = asyncio.run(Ntfy("https://ntfy.example/secret-topic").send("t", "m", 3, "x", photo=False))
    assert err == "HTTP 403 Forbidden"


def test_network_errors_are_redacted():
    n = Ntfy("https://ntfy.example/secret-topic")
    assert "secret-topic" not in n.redact("ConnectError: failed for https://ntfy.example/secret-topic?x=1")
