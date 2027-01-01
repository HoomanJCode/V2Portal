"""Subscription fetching (HTTP, file://, paste://)."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx

from ..errors import V2RayCLIError


DEFAULT_USER_AGENT = "v2rayN/6.23"


class FetchError(V2RayCLIError):
    """A typed failure while fetching a subscription."""


def validate_subscription_url(url: str) -> str:
    """Validate and normalize a supported subscription URL without fetching it."""
    if not isinstance(url, str) or not url.strip():
        raise FetchError("subscription URL must be non-empty text")
    url = url.strip()
    raw_scheme, separator, remainder = url.partition(":")
    scheme = raw_scheme.lower()
    if not separator or scheme not in ("http", "https", "file", "paste"):
        raise FetchError("unsupported subscription URL scheme")
    url = f"{scheme}:{remainder}"
    if scheme == "paste":
        payload = remainder[2:] if remainder.startswith("//") else remainder
        if not payload.strip():
            raise FetchError("paste subscription URL must include a payload")
        return url
    parsed = urlsplit(url)
    if scheme in ("http", "https"):
        if not parsed.hostname:
            raise FetchError(f"{scheme} subscription URL must include a host")
        try:
            parsed.port
        except ValueError as exc:
            raise FetchError(f"invalid subscription URL port: {exc}") from exc
    elif scheme == "file" and not parsed.path and not parsed.netloc:
        raise FetchError("file subscription URL must include a path")
    return url


def resolve_proxy_arg(store, proxy: str | None) -> str | None:
    """Normalize a proxy argument into an httpx proxy URL.

    Accepts either a URL (``socks5://host:port`` / ``http://host:port``) or
    a server ID: a server running a local inbound is referenced as
    ``socks5://127.0.0.1:PORT`` (or ``http://`` for an http-only server).
    Returns None for an empty value and raises ValueError for anything
    that matches neither.
    """
    if proxy is None or not str(proxy).strip():
        return None
    value = str(proxy).strip()
    if value.lower() == "direct":
        return None
    if value.lower() == "env":
        return "env"
    if "://" in value:
        return value
    server = store.get_server(value) if store is not None else None
    if server is None:
        raise ValueError(
            "proxy must be a URL (socks5://host:port), a server id, direct, or env"
        )
    scheme = "http" if server.protocol == "http" else "socks5"
    return f"{scheme}://127.0.0.1:{server.port}"


def fetch(url: str, user_agent: str | None = None, proxy: str | None = None) -> tuple[str, dict]:
    """Return ``(body, headers)`` for a subscription URL.

    Supports ``https://``/``http://`` (via httpx), ``file://`` (local path),
    and ``paste://<payload>`` (inline payload). Header keys are lowercased.
    No proxy means a direct request, ignoring ambient proxy variables.
    An explicit proxy URL routes through that proxy; ``env`` opts in to
    HTTPX environment proxy settings. TLS verification remains enabled.
    """
    url = validate_subscription_url(url)
    if user_agent is not None and not isinstance(user_agent, str):
        raise FetchError("subscription user agent must be text")
    if proxy is not None and not isinstance(proxy, str):
        raise FetchError("proxy must be text")
    if url.startswith("paste://"):
        return url[len("paste://") :], {}
    if url.startswith("file://"):
        parsed = urlsplit(url)
        if parsed.netloc not in ("", "localhost"):
            if os.name != "nt":
                raise FetchError("file subscription URL must reference a local path")
            path = Path(f"//{parsed.netloc}{unquote(parsed.path)}")
        else:
            path_text = unquote(parsed.path)
            if os.name == "nt" and len(path_text) >= 3 and path_text[0] == "/" and path_text[2] == ":":
                path_text = path_text[1:]
            path = Path(path_text)
        if not path.exists():
            raise FetchError(f"file not found: {path}")
        try:
            return path.read_text(encoding="utf-8", errors="replace"), {}
        except OSError as exc:
            raise FetchError(f"could not read subscription file: {path}") from exc
    if not url.startswith(("http://", "https://")):
        raise FetchError("unsupported subscription URL scheme")

    headers = {"User-Agent": user_agent or DEFAULT_USER_AGENT}
    # httpx otherwise inherits HTTP_PROXY, HTTPS_PROXY and ALL_PROXY even
    # when the user did not select a subscription proxy. Opt in to those
    # settings explicitly, and never silently route through them.
    use_env = proxy == "env"
    route = "environment proxy" if use_env else ("selected proxy" if proxy else "direct")
    client_opts: dict = {"follow_redirects": True, "timeout": 30.0, "headers": headers,
                         "trust_env": use_env}
    if proxy and not use_env:
        client_opts["proxy"] = proxy
    try:
        with httpx.Client(**client_opts) as client:
            resp = client.get(url)
            resp.raise_for_status()
            return resp.text, {k.lower(): v for k, v in resp.headers.items()}
    except httpx.TimeoutException as exc:
        raise FetchError(f"request timed out ({type(exc).__name__}; {route}) — check the connection") from None
    except httpx.ProxyError:
        raise FetchError(f"proxy connection failed ({route})") from None
    except httpx.ConnectError as exc:
        # Inspect the category only: exception strings can contain a URL,
        # username, password, or token. Never print them.
        detail = str(exc).lower()
        kind = "TLS certificate verification failed" if "certificate" in detail else "connection failed"
        raise FetchError(f"{kind} ({route})") from None
    except httpx.HTTPStatusError as exc:
        raise FetchError(f"http {exc.response.status_code} ({route})") from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, ImportError) as exc:
        raise FetchError(f"subscription request failed ({type(exc).__name__}; {route})") from None
