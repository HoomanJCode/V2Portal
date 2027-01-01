import pytest

from v2portal.subs import fetcher
from v2portal.subs.fetcher import FetchError, fetch


def test_file_fetch(tmp_path):
    f = tmp_path / "sub.txt"
    f.write_text("vmess://x\n")
    body, headers = fetch(f.as_uri())
    assert body == "vmess://x\n"
    assert headers == {}


def test_file_fetch_decodes_url_escaped_path(tmp_path):
    f = tmp_path / "sub with spaces.txt"
    f.write_text("vless://x\n")

    body, headers = fetch(f.as_uri())

    assert body == "vless://x\n"
    assert headers == {}


def test_paste_fetch():
    body, headers = fetch("paste://vless://x")
    assert body == "vless://x"
    assert headers == {}


def test_paste_fetch_accepts_json_array_payload():
    body, headers = fetch("paste://[]")
    assert body == "[]"
    assert headers == {}


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "   ",
        "ftp://example.com/sub",
        "https://",
        "http://example.com:bad/sub",
        "file://",
        "paste://",
    ],
)
def test_invalid_subscription_urls_raise_typed_error(url):
    with pytest.raises(FetchError):
        fetch(url)


def test_invalid_user_agent_raises_typed_error():
    with pytest.raises(FetchError, match="user agent"):
        fetch("paste://links", user_agent=123)


def test_file_missing_raises(tmp_path):
    with pytest.raises(FetchError):
        fetch((tmp_path / "nope.txt").as_uri())


def test_http_fetch_mocked(monkeypatch):
    captured = {}

    class FakeResponse:
        text = "vmess://x"
        headers = {"Subscription-Userinfo": "upload=1; download=2; total=3; expire=1700000000"}

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            return FakeResponse()

    monkeypatch.setattr(fetcher.httpx, "Client", FakeClient)
    body, headers = fetch("https://example.com/sub")
    assert body == "vmess://x"
    assert headers["subscription-userinfo"].startswith("upload=1")
    assert captured["headers"]["User-Agent"] == fetcher.DEFAULT_USER_AGENT

    fetch("https://example.com/sub", user_agent="custom-client")
    assert captured["headers"]["User-Agent"] == "custom-client"

    fetch("HTTPS://example.com/sub")
    assert captured["headers"]["User-Agent"] == fetcher.DEFAULT_USER_AGENT


def test_http_fetch_passes_proxy(monkeypatch):
    captured = {}

    class FakeResponse:
        text = "ok"
        headers = {}

        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            return FakeResponse()

    monkeypatch.setattr(fetcher.httpx, "Client", FakeClient)

    fetch("https://example.com/sub", proxy="socks5://127.0.0.1:1080")
    assert captured["proxy"] == "socks5://127.0.0.1:1080"

    captured.clear()
    fetch("https://example.com/sub")
    assert "proxy" not in captured
    assert captured["trust_env"] is False

    captured.clear()
    fetch("https://example.com/sub", proxy="env")
    assert "proxy" not in captured
    assert captured["trust_env"] is True


def test_invalid_proxy_type_raises():
    with pytest.raises(FetchError, match="proxy must be text"):
        fetch("paste://x", proxy=123)


# -- proxy argument resolution ---------------------------------------------


def _store(tmp_path):
    from v2portal.storage import ConfigStore

    store = ConfigStore(tmp_path / "c.json")
    store.load()
    return store


def test_resolve_proxy_arg_url_passthrough(tmp_path):
    store = _store(tmp_path)
    assert (
        fetcher.resolve_proxy_arg(store, "socks5://127.0.0.1:1080")
        == "socks5://127.0.0.1:1080"
    )
    assert (
        fetcher.resolve_proxy_arg(store, "http://proxy.example:8080")
        == "http://proxy.example:8080"
    )
    assert fetcher.resolve_proxy_arg(store, None) is None
    assert fetcher.resolve_proxy_arg(store, "   ") is None


def test_resolve_proxy_arg_server_id(tmp_path):
    from v2portal.models import Server

    store = _store(tmp_path)
    sv = store.add_server(Server(name="s", port=1081, protocol="mixed"))
    http_sv = store.add_server(Server(name="h", port=8080, protocol="http"))
    # mixed/socks servers are reached as socks5 on localhost
    assert fetcher.resolve_proxy_arg(store, sv.id) == "socks5://127.0.0.1:1081"
    # http-only servers as http
    assert fetcher.resolve_proxy_arg(store, http_sv.id) == "http://127.0.0.1:8080"


def test_resolve_proxy_arg_unknown_raises(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(ValueError, match="proxy must be a URL"):
        fetcher.resolve_proxy_arg(store, "not-a-server")


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (fetcher.httpx.ConnectTimeout("sensitive-url"), "timed out"),
        (fetcher.httpx.ProxyError("proxy-user:proxy-password"), "proxy connection failed"),
        (fetcher.httpx.ConnectError("SSL certificate failure sensitive-url"), "TLS certificate verification failed"),
        (fetcher.httpx.ConnectError("sensitive-url"), "connection failed"),
    ],
)
def test_http_failure_is_typed_and_redacted(monkeypatch, failure, message):
    class Client:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def get(self, url):
            raise failure

    monkeypatch.setattr(fetcher.httpx, "Client", Client)
    with pytest.raises(FetchError, match=message) as exc:
        fetch("https://example.com/sub/sensitive-url",
              proxy="http://proxy-user:proxy-password@example.com:8080")
    assert "selected proxy" in str(exc.value)
    assert "proxy-password" not in str(exc.value)
    assert "sensitive-url" not in str(exc.value)


def test_resolve_direct_and_env_modes(tmp_path):
    store = _store(tmp_path)
    assert fetcher.resolve_proxy_arg(store, "direct") is None
    assert fetcher.resolve_proxy_arg(store, "env") == "env"

def test_direct_fetch_ignores_ambient_proxy(monkeypatch):
    import os
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"fixture")
        def log_message(self, *args):
            pass

    for key in tuple(os.environ):
        if key.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/sub"
        body, _ = fetch(url)
        assert body == "fixture"
        with pytest.raises(FetchError, match="environment proxy"):
            fetch(url, proxy="env")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
