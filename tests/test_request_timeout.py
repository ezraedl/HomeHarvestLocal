"""Per-request HTTP timeout — no live Realtor calls."""

from unittest.mock import MagicMock, patch

import pytest

from homeharvest import scrape_property
from homeharvest.core.scrapers import (
    DEFAULT_REQUEST_TIMEOUT,
    Scraper,
    ScraperInput,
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


def test_graphql_post_passes_timeout_to_session_and_requests():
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
        with patch("homeharvest.core.scrapers.realtor.requests.post", return_value=mock_response) as std_post:
            with patch("homeharvest.core.scrapers.realtor.time.sleep", return_value=None):
                scraper._graphql_post("query Q { x }", {}, "Q")

    assert session_post.call_args.kwargs.get("timeout") == 0.01
    assert std_post.call_args.kwargs.get("timeout") == 0.01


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
        with patch("homeharvest.core.scrapers.realtor.requests.post", side_effect=_slow_post):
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
