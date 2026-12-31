from pytossinvest_mcp.config import Settings
from pytossinvest_mcp.server import run_server


def test_run_server_http_serves_auth_wrapped_app(monkeypatch):
    from mcp.server import MCPServer
    import pytossinvest_mcp.http as http_mod

    captured = {}

    def fake_serve(app, *, host, port):
        captured["app"] = app
        captured["host"] = host
        captured["port"] = port

    monkeypatch.setattr(http_mod, "serve_http", fake_serve)

    mcp = MCPServer("t")
    settings = Settings(_env_file=None, transport="http", auth_token="secret",
                        http_host="0.0.0.0", http_port=9999, mode="read_only")
    run_server(settings, mcp)

    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 9999
    assert captured["app"] is not None          # the auth-wrapped ASGI app, not the bare mcp


def test_run_server_stdio_calls_mcp_run(monkeypatch):
    import pytossinvest_mcp.http as http_mod

    served = []
    monkeypatch.setattr(http_mod, "serve_http",
                        lambda *a, **k: served.append("http"))

    calls = []

    class StubMcp:
        def run(self):
            calls.append("run")

    settings = Settings(_env_file=None, transport="stdio", mode="read_only")
    run_server(settings, StubMcp())

    assert calls == ["run"]
    assert served == []                          # http path untouched in stdio mode


def test_main_shares_one_pool_and_closes_resources_on_failure(monkeypatch):
    import pytest
    import pytossinvest_mcp.server as server
    fakeredis = pytest.importorskip("fakeredis")
    settings = Settings(_env_file=None, state_backend="redis", redis_url="redis://x")
    pools, brokers = [], []

    class Pool(fakeredis.FakeStrictRedis):
        closed_by_server = False

        def close(self):
            self.closed_by_server = True
            super().close()

    def connect(url):
        pools.append(Pool(decode_responses=True))
        return pools[-1]

    make_client = server.build_client

    def build(*args, **kwargs):
        brokers.append(make_client(*args, **kwargs))
        return brokers[-1]

    def fail(*args):
        raise OSError("listen failed")

    monkeypatch.setattr(server, "Settings", lambda: settings)
    monkeypatch.setattr(server, "_redis_from_url", connect)
    monkeypatch.setattr(server, "build_client", build)
    monkeypatch.setattr(server, "run_server", fail)
    with pytest.raises(OSError, match="listen failed"):
        server.main()
    assert len(pools) == 1 and pools[0].closed_by_server
    assert brokers[0]._http.is_closed


def test_main_does_not_log_order_urls_or_override_application_logging(tmp_path, monkeypatch, caplog):
    import logging
    import httpx
    import pytossinvest_mcp.server as server

    settings = Settings(_env_file=None, mode="read_only", audit_log_path=str(tmp_path / "audit.log"))
    monkeypatch.setattr(server, "Settings", lambda: settings)
    log = logging.getLogger("httpx")
    monkeypatch.setattr(log, "level", logging.NOTSET)
    caplog.set_level(logging.INFO)

    def run(*args):
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json={}))
        with httpx.Client(transport=transport) as client:
            client.get("https://broker.example.test/orders/private-order-id?symbol=private-symbol")
        log.warning("test transport warning")

    monkeypatch.setattr(server, "run_server", run)
    server.main()
    assert "private-order-id" not in caplog.text and "private-symbol" not in caplog.text
    assert "test transport warning" in caplog.text
    assert log.level == logging.NOTSET
