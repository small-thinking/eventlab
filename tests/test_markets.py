import httpx
import pytest

from eventlab.markets import discover, refresh


def mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def response(request, payload, status=200):
    return httpx.Response(status, json=payload, request=request)


def kalshi_market(**extra):
    raw = {
        "ticker": "KX-T",
        "event_ticker": "KX",
        "market_type": "binary",
        "title": "A?",
        "status": "active",
        "result": "",
        "created_time": "2026-12-24T00:00:00Z",
        "open_time": "2026-12-24T00:00:00Z",
        "close_time": "2026-12-25T00:00:00Z",
        "yes_ask_dollars": "0.42",
        "no_ask_dollars": "0.60",
        "yes_ask_size_fp": "12.5",
        "yes_bid_size_fp": "8",
        "volume_fp": "100",
    }
    return {**raw, **extra}


def poly_market(**extra):
    raw = {
        "slug": "match-winner",
        "question": "Winner?",
        "category": "Sports",
        "description": "Final result",
        "active": True,
        "closed": False,
        "createdAt": "2026-12-24T00:00:00Z",
        "startDate": "2026-12-24T00:00:00Z",
        "endDate": "2026-12-25T00:00:00Z",
        "volume": 42,
        "metadata": {"event_id": "game-1"},
    }
    return {**raw, **extra}


def test_kalshi_cursor_and_quote_fields():
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        return response(
            request, {"markets": [kalshi_market()], "cursor": "next" if len(calls) == 1 else ""}
        )

    with mock_client(handler) as client:
        first, checkpoint = discover("kalshi", {}, 1798070400, client=client)
        second, end = discover("kalshi", checkpoint, 1798070401, client=client)
    assert first[0]["ticker"] == second[0]["ticker"]
    assert first[0]["yes_ask"] == 0.42
    assert first[0]["no_size"] == 8
    assert calls[1]["cursor"] == "next"
    assert end["cursor"] == ""
    assert end["lower"] == 1798070400 - 120


def test_kalshi_invalid_quote_and_settlement():
    raw = kalshi_market(yes_ask_dollars="NaN", no_ask_dollars="1.5")

    def handler(request):
        if request.url.path.endswith("/KX-T"):
            return response(request, {"market": kalshi_market(status="finalized", result="no")})
        return response(request, {"markets": [raw], "cursor": ""})

    with mock_client(handler) as client:
        markets, _ = discover("kalshi", {}, 1798070400, client=client)
        settled = refresh(markets[0], 1798070401, client=client)
    assert markets[0]["yes_ask"] is None and markets[0]["no_ask"] is None
    assert settled["status"] == "settled" and settled["outcome"] == 0
    assert settled["yes_ask"] is None


def test_poly_offset_and_book_prices():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/v1/markets":
            return response(request, {"markets": [poly_market()] * 50})
        if request.url.path.endswith("/book"):
            return response(
                request,
                {
                    "marketData": {
                        "state": "MARKET_STATE_OPEN",
                        "offers": [
                            {"px": {"value": "0.71"}, "qty": "3"},
                            {"px": {"value": "0.69"}, "qty": "2"},
                        ],
                        "bids": [{"px": {"value": "0.64"}, "qty": "5"}],
                    }
                },
            )
        return response(request, {"market": poly_market()})

    with mock_client(handler) as client:
        found, checkpoint = discover("polymarket_us", {}, 1798070400, client=client)
        _, checkpoint2 = discover("polymarket_us", checkpoint, 1798070401, client=client)
        fresh = refresh(found[0], 1798070402, client=client)
    assert found[0]["event"] == "game-1"
    assert found[0]["yes_ask"] is None
    assert checkpoint["offset"] == 50
    assert checkpoint2["offset"] == 95
    assert dict(calls[1].url.params)["offset"] == "45"
    assert (fresh["yes_ask"], fresh["no_ask"], fresh["yes_size"], fresh["no_size"]) == (
        0.69,
        0.36,
        2,
        5,
    )


def test_poly_closed_without_settlement_is_not_resolved():
    def handler(request):
        if request.url.path.endswith("/settlement"):
            return response(request, {}, 404)
        return response(request, {"market": poly_market(closed=True, active=False)})

    with mock_client(handler) as client:
        market = refresh(
            {"venue": "polymarket_us", "ticker": "match-winner"}, 1798070400, client=client
        )
    assert market["status"] == "closed" and market["outcome"] is None
    assert market["yes_ask"] is None


def test_poly_binary_settlement_only():
    def handler(request):
        if request.url.path.endswith("/settlement"):
            return response(request, {"slug": "match-winner", "settlement": "0.5"})
        return response(request, {"market": poly_market(closed=True, active=False)})

    with mock_client(handler) as client:
        market = refresh(
            {"venue": "polymarket_us", "ticker": "match-winner"}, 1798070400, client=client
        )
    assert market["status"] == "closed" and market["outcome"] is None


def test_discover_failure_does_not_advance_checkpoint():
    def handler(request):
        return response(request, {"error": "unexpected"})

    checkpoint = {"offset": 50}
    with mock_client(handler) as client:
        with pytest.raises(ValueError):
            discover("polymarket_us", checkpoint, 1798070400, client=client)
    assert checkpoint == {"offset": 50}


def test_discovery_skips_missing_or_malformed_times():
    def handler(request):
        if request.url.host == "gateway.polymarket.us":
            return response(
                request, {"markets": [poly_market(endDate="nonsense"), poly_market(createdAt=None)]}
            )
        return response(
            request,
            {
                "markets": [kalshi_market(close_time="bad"), kalshi_market(open_time=None)],
                "cursor": "",
            },
        )

    with mock_client(handler) as client:
        kalshi, _ = discover("kalshi", {}, 1798070400, client=client)
        poly, _ = discover("polymarket_us", {}, 1798070400, client=client)
    assert kalshi == [] and poly == []


def test_poly_book_skips_empty_and_malformed_levels():
    def handler(request):
        if request.url.path.endswith("/book"):
            return response(
                request,
                {
                    "marketData": {
                        "state": "MARKET_STATE_OPEN",
                        "offers": [
                            {"px": {"value": "NaN"}, "qty": "8"},
                            {"px": {"value": "0.42"}, "qty": "0"},
                        ],
                        "bids": [{"px": {"value": "1.2"}, "qty": "4"}],
                    }
                },
            )
        return response(request, {"market": poly_market()})

    with mock_client(handler) as client:
        market = refresh(
            {"venue": "polymarket_us", "ticker": "match-winner"}, 1798070400, client=client
        )
    assert market["yes_ask"] is None and market["no_ask"] is None
    assert market["yes_size"] is None and market["no_size"] is None


def test_pm_missing_listing_volume_uses_book_stats_and_specific_option():
    def handler(request):
        if request.url.path.endswith("/book"):
            return response(
                request,
                {
                    "marketData": {
                        "stats": {"sharesTraded": "1000"},
                        "state": "MARKET_STATE_OPEN",
                        "bids": [{"px": {"value": "0.99"}, "qty": "3"}],
                    }
                },
            )
        return response(request, {"market": poly_market(title="Player A", volume=None)})

    with mock_client(handler) as client:
        m = refresh({"venue": "polymarket_us", "ticker": "match-winner"}, 1798070400, client=client)
    assert m["title"] == "Winner? · Player A"
    assert m["volume"] == 1000
    assert m["yes_ask"] is None and m["no_ask"] == 0.01
