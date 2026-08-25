"""Per-request HTTP timeout — no live Realtor calls."""

import ast
import inspect
import socketserver
import textwrap
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from homeharvest import scrape_property
from homeharvest.core.scrapers import (
    DEFAULT_REQUEST_TIMEOUT,
    USE_CURL_CFFI,
    Scraper,
    ScraperInput,
    _new_http_session,
    sanitize_proxy_for_log,
)
from homeharvest.core.scrapers.models import ListingType, ReturnType
from homeharvest.core.scrapers.realtor import RealtorScraper


def test_sanitize_proxy_for_log_strips_credentials():
    assert sanitize_proxy_for_log("http://user:s3cret@gw.example.com:823") == "gw.example.com:823"
    assert sanitize_proxy_for_log(None) == "none"
    assert "s3cret" not in sanitize_proxy_for_log("http://user:s3cret@host:1")
    assert "user:" not in sanitize_proxy_for_log("http://user:s3cret@host:1")


def test_scraper_input_stores_request_timeout():
    inp = ScraperInput(
        location="44137",
        listing_type=ListingType.FOR_SALE,
        request_timeout=12,
    )
    assert inp.request_timeout == 12


def test_scraper_default_request_timeout_is_30():
    inp = ScraperInput(location="44137", listing_type=ListingType.FOR_SALE)
    scraper = RealtorScraper(inp)
    assert scraper.request_timeout == DEFAULT_REQUEST_TIMEOUT == 30


def test_graphql_post_passes_timeout_to_session_only():
    inp = ScraperInput(
        location="44137",
        listing_type=ListingType.FOR_SALE,
        request_timeout=0.01,
    )
    scraper = RealtorScraper(inp)
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"data": {}}

    with patch.object(scraper.session, "post", return_value=mock_response) as session_post:
        with patch("homeharvest.core.scrapers.realtor.requests.post") as std_post:
            with patch("homeharvest.core.scrapers.realtor.time.sleep", return_value=None):
                scraper._graphql_post("query Q { x }", {}, "Q")

    assert session_post.call_args.kwargs.get("timeout") == 0.01
    std_post.assert_not_called()


def test_hanging_request_raises_when_timeout_set():
    """A request that would hang must raise once timeout= is honored — no live Realtor."""

    class _Timeout(Exception):
        pass

    inp = ScraperInput(
        location="44137",
        listing_type=ListingType.FOR_SALE,
        request_timeout=0.01,
    )
    scraper = RealtorScraper(inp)

    def _slow_post(*_args, **kwargs):
        timeout = kwargs.get("timeout")
        if timeout is not None:
            raise _Timeout(f"operation timed out after {timeout} seconds")
        raise AssertionError("timeout= was not passed; request would hang")

    with patch.object(scraper.session, "post", side_effect=_slow_post):
        with patch("homeharvest.core.scrapers.realtor.time.sleep", return_value=None):
            with pytest.raises(_Timeout, match="timed out"):
                scraper._graphql_post("query Q { x }", {}, "Q")


def test_get_access_token_passes_timeout():
    mock_response = MagicMock()
    mock_response.json.return_value = {"access_token": "tok"}

    with patch("homeharvest.core.scrapers.USE_CURL_CFFI", False):
        with patch("homeharvest.core.scrapers.requests.post", return_value=mock_response) as post:
            token = Scraper.get_access_token(request_timeout=0.01)

    assert token == "tok"
    assert post.call_args.kwargs.get("timeout") == 0.01


def test_scrape_property_accepts_request_timeout_kwarg():
    """scrape_property forwards request_timeout into ScraperInput (mocked search)."""
    captured = {}

    class _FakeSite:
        def __init__(self, scraper_input):
            captured["timeout"] = scraper_input.request_timeout

        def search(self):
            return []

    with patch("homeharvest.RealtorScraper", _FakeSite):
        scrape_property(location="44137", listing_type="sold", request_timeout=0.01, parallel=False)

    assert captured["timeout"] == 0.01


def test_new_http_session_passes_timeout_when_supported():
    with patch("homeharvest.core.scrapers.requests.Session") as sess:
        sess.return_value = MagicMock()
        _new_http_session(timeout=12)

    assert sess.call_args.kwargs.get("timeout") == 12


def test_new_http_session_omits_timeout_when_constructor_rejects_it():
    calls = []

    def _session(**kwargs):
        calls.append(dict(kwargs))
        if "timeout" in kwargs:
            raise TypeError("Session() got an unexpected keyword argument 'timeout'")
        return MagicMock()

    with patch("homeharvest.core.scrapers.requests.Session", side_effect=_session):
        session = _new_http_session(timeout=12)

    assert calls[0].get("timeout") == 12
    assert "timeout" not in calls[1]
    assert session is not None


def test_graphql_post_does_not_call_stdlib_requests():
    """Dual stdlib requests.post overwrite must not run."""
    source = textwrap.dedent(inspect.getsource(RealtorScraper._graphql_post))
    tree = ast.parse(source)
    stdlib_post_calls = []

    class _Visitor(ast.NodeVisitor):
        def visit_Call(self, node):
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "post"
                and isinstance(func.value, ast.Name)
                and func.value.id == "requests"
            ):
                stdlib_post_calls.append(node)
            self.generic_visit(node)

    _Visitor().visit(tree)
    assert stdlib_post_calls == [], "stdlib requests.post must not overwrite the session response"

    inp = ScraperInput(
        location="44137",
        listing_type=ListingType.FOR_SALE,
        request_timeout=0.01,
    )
    scraper = RealtorScraper(inp)
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"data": {}}

    with patch.object(scraper.session, "post", return_value=mock_response):
        with patch("homeharvest.core.scrapers.realtor.requests.post") as std_post:
            with patch("homeharvest.core.scrapers.realtor.time.sleep", return_value=None):
                scraper._graphql_post("query Q { x }", {}, "Q")

    std_post.assert_not_called()


def test_hanging_socket_aborts_within_timeout():
    """Local TCP hang that never sends a body must raise in < 3s with request_timeout=0.5.

    http.server can close immediately (curl 52) against curl_cffi impersonate; a raw
    accepted socket that reads then holds the connection is the production hang analog.
    """
    pytest.importorskip("curl_cffi")
    assert USE_CURL_CFFI, "hanging-socket abort must be proven on curl_cffi (production client)"
    from curl_cffi.requests.exceptions import Timeout as CurlTimeout

    release = threading.Event()

    class _HangHandler(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                self.request.settimeout(1)
                try:
                    self.request.recv(65536)
                except Exception:
                    pass
                release.wait(30)
            except Exception:
                pass

    class _HangServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = _HangServer(("127.0.0.1", 0), _HangHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _host, port = server.server_address
        inp = ScraperInput(
            location="44137",
            listing_type=ListingType.FOR_SALE,
            request_timeout=0.5,
        )
        scraper = RealtorScraper(inp)
        scraper.SEARCH_GQL_URL = f"http://127.0.0.1:{port}/"
        started = time.perf_counter()
        with patch("homeharvest.core.scrapers.realtor.time.sleep", return_value=None):
            with pytest.raises(CurlTimeout, match=r"timed out|28"):
                scraper._graphql_post("query Q { x }", {}, "Q")
        elapsed = time.perf_counter() - started
        assert elapsed < 3.0, f"hung GraphQL post took {elapsed:.2f}s; timeout did not abort"
        assert elapsed >= 0.3, f"failed in {elapsed:.3f}s; not a hang timeout (curl 28)"
    finally:
        release.set()
        server.shutdown()
        server.server_close()

