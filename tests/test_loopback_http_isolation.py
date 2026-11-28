"""A loopback test client never uses the proxy variables of the machine that runs it.

A test that talks to its own server must fail for a product defect, not for a
local proxy setting (RM19, spec section 6).
"""

from fastapi import FastAPI

from api_helpers import RunningServer, loopback_client


def test_a_loopback_client_ignores_an_ambient_http_proxy(monkeypatch):
    """RM19: HTTP_PROXY points at a dead local port, and the loopback server still answers."""
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"ready": True}

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    for name in (
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)

    with RunningServer(app) as running:
        with loopback_client(base_url=running.origin) as client:
            response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"ready": True}
