"""Tests for unified Equip-Bid (Aeritech JSON API) client, normalizers, and filters."""

from datetime import datetime, timezone

import pytest

from app import scraper


@pytest.fixture(autouse=True)
def _clear_caches():
    scraper._AUCTION_SHIPPING_CACHE.clear()
    scraper._SLABS_CACHE = None
    yield
    scraper._AUCTION_SHIPPING_CACHE.clear()
    scraper._SLABS_CACHE = None


def test_parse_api_utc_and_display():
    assert scraper.parse_api_utc("2026-11-29T01:35:00") == "2026-11-29T01:35:00Z"
    assert scraper.parse_api_utc("2026-11-28T13:26:19.739") == "2026-11-28T13:26:19Z"
    assert scraper.parse_api_utc("2026-12-04T01:15:00Z") == "2026-12-04T01:15:00Z"
    assert scraper.parse_api_utc("") is None
    assert scraper.parse_api_utc("not-a-date") is None

    # 2026-11-29T01:35:00Z == 11/28/2026 7:35 PM CST (-06:00)
    assert scraper.format_closing_display("2026-11-29T01:35:00Z") == "11/28/2026 7:35 PM CST"
    now = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    assert scraper.format_time_remaining("2026-11-29T01:35:00Z", now_utc=now) == "13h 35m"
    assert scraper.format_time_remaining("2026-11-28T11:00:00Z", now_utc=now) == "Closed"


def test_calculate_bid_prices():
    assert scraper.calculate_bid_prices(1, 0) == (0.0, 1.0)
    assert scraper.calculate_bid_prices(5, 0) == (0.0, 5.0)
    assert scraper.calculate_bid_prices(6, 3) == (6.0, 7.0)
    assert scraper.calculate_bid_prices(25, 4) == (25.0, 27.0)
    assert scraper.calculate_bid_prices(150, 8) == (150.0, 160.0)
    assert scraper.calculate_bid_prices(500, 12) == (500.0, 525.0)


@pytest.mark.parametrize(
    ("raw_html", "expected"),
    [
        ("<p>Nationwide Shipping is available.</p>", "Shipping Available"),
        (
            "<p>We will ship all items that we offer on this auction. Items that are won and shipped will have a $0.75 per item fee.</p>",
            "Shipping Available",
        ),
        ("<p>Willing To Ship Items If Customers PAY For Shipping.</p>", "Shipping Available"),
        (
            "<p>All shipping requests must be submitted directly to our shipping team after your auction has closed.</p>",
            "Shipping Available",
        ),
        ("<p>No shipping</p>", "No Shipping"),
        ("<p>Shipping Unavailable</p>", "No Shipping"),
        ("<p>Shipping Is Not Available For This Auction</p>", "No Shipping"),
        (
            "<p>Shipping is not available unless otherwise specified in the IMPORTANT INFO section</p>",
            "Shipping Depends Upon Item",
        ),
        ("<p>We Do Not Ship Unless The Item Is Noted</p>", "Shipping Depends Upon Item"),
        ("<p>Shipping</p>", ""),
        ("", ""),
    ],
)
def test_classify_shipping_policy(raw_html, expected):
    assert scraper.classify_shipping_policy(raw_html) == expected


def test_has_shipping_available():
    assert scraper.has_shipping_available("Shipping Available") is True
    assert scraper.has_shipping_available("shipping available") is True
    assert scraper.has_shipping_available("No Shipping") is False
    assert scraper.has_shipping_available("") is False
    assert scraper.has_shipping_available("Shipping Depends Upon Item") is False
    assert scraper.has_shipping_available("Shipping Depends Upon Item", allow_depends=True) is True


def test_filter_lot_item():
    item = {
        "title": "Miller MIG 211 Welder with Spool Gun",
        "category": "Metal Fabrication",
        "current_bid": 225.0,
    }
    # Comma-separated must_include matches ANY (OR)
    assert scraper.filter_lot_item(
        item,
        {"must_include": "miller, lincoln", "exclude_words": "broken, parts", "min_bid": 100, "max_bid": 300},
    )
    assert scraper.filter_lot_item(item, {"must_include": "hobart, fabrication"})
    assert not scraper.filter_lot_item(item, {"must_include": "lincoln, hobart"})
    assert not scraper.filter_lot_item(item, {"exclude_words": "spool"})
    assert not scraper.filter_lot_item(item, {"must_include": "tig"})
    assert not scraper.filter_lot_item(item, {"max_bid": 200})
    assert not scraper.filter_lot_item(item, {"min_bid": 250})


def test_filter_lot_item_regex():
    welder = {
        "title": "Miller MIG 211 Welder with Spool Gun",
        "category": "Metal Fabrication",
        "current_bid": 225.0,
    }
    alarm = {
        "title": "Home Alarm Monitor with Spring Mount",
        "category": "Electronics",
        "current_bid": 40.0,
    }

    # Case-insensitive alternation and lookahead AND
    assert scraper.filter_lot_item(welder, {"must_include": r"\b(intel|miller)\b", "use_regex": True})
    assert scraper.filter_lot_item(welder, {"must_include": r"(?=.*miller)(?=.*mig)", "use_regex": True})
    assert not scraper.filter_lot_item(welder, {"must_include": r"(?=.*miller)(?=.*tig)", "use_regex": True})
    # Category matching in must_include
    assert scraper.filter_lot_item(welder, {"must_include": r"metal\s+fab", "use_regex": True})
    # Word-boundary exclusion avoids false positives ("alarm" / "spring")
    assert scraper.filter_lot_item(alarm, {"exclude_words": r"\b(arm|ring)\b", "use_regex": True})
    assert not scraper.filter_lot_item(alarm, {"exclude_words": r"\bmount\b", "use_regex": True})


def test_filter_lot_item_global_exclude_independent():
    item_with_wattage = {
        "title": "Dell Workstation 750W Power Supply",
        "category": "Computers",
        "current_bid": 80.0,
    }
    item_laptop = {
        "title": "Dell Precision Laptop 65W",
        "category": "Computers",
        "current_bid": 120.0,
    }

    # Per-search word mode + global regex containing comma quantifier {2,4}
    cfg = {
        "must_include": "dell, hp",
        "exclude_words": "laptop",
        "use_regex": False,
        "global_exclude_words": r"\b\d{3,4}w\b",
        "global_exclude_use_regex": True,
    }
    assert not scraper.filter_lot_item(item_with_wattage, cfg)
    assert not scraper.filter_lot_item(item_laptop, cfg)

    # Reverse mixed mode: per-search regex + global word list
    cfg_reverse = {
        "must_include": r"\bdell\b",
        "exclude_words": r"\b\d{3,4}w\b",
        "use_regex": True,
        "global_exclude_words": "laptop, tablet",
        "global_exclude_use_regex": False,
    }
    assert not scraper.filter_lot_item(item_with_wattage, cfg_reverse)
    assert not scraper.filter_lot_item(item_laptop, cfg_reverse)
    assert scraper.filter_lot_item(
        {"title": "Dell Precision 3630", "category": "Computers", "current_bid": 100.0},
        cfg_reverse,
    )


def test_filter_lot_item_invalid_regex_fails_safely():
    item = {"title": "Miller Welder", "category": "Tools", "current_bid": 50.0}
    assert not scraper.filter_lot_item(item, {"must_include": "[unclosed", "use_regex": True})
    assert scraper.filter_lot_item(item, {"exclude_words": "[unclosed", "use_regex": True})
    assert scraper.filter_lot_item(
        item, {"global_exclude_words": "[unclosed", "global_exclude_use_regex": True}
    )


def test_extract_item_ids_from_url():
    text = """
    https://www.equip-bid.com/item/flx65r-700-lumen-led-headlamp-1665187
    https://www.equip-bid.com/item/closed/vintage-lamp-1653881?foo=bar
    https://www.equip-bid.com/item/1688001
    https://www.equip-bid.com/item?id=1688002
    https://www.ebauction.com/item/legacy-redirected-lot-1700001
    https://www.equip-bid.com/auction/48423/item/12963
    """
    assert scraper.extract_item_ids_from_url(text) == [
        "1665187",
        "1653881",
        "1688001",
        "1688002",
        "1700001",
    ]


@pytest.mark.asyncio
async def test_scrape_search_lots_with_shippable_out_of_range(monkeypatch):
    class FakeResp:
        def __init__(self, data):
            self._data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    calls = []
    client_headers = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            client_headers.append(dict(kwargs.get("headers") or {}))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, params=None):
            calls.append((url, dict(params or {})))
            if url.endswith("/master/getBidIncrementSlabs"):
                return FakeResp(
                    {
                        "succeeded": True,
                        "data": [
                            {"highPrice": 19.0, "incrementAmount": 1.0},
                            {"highPrice": 49.0, "incrementAmount": 2.0},
                        ],
                    }
                )
            if url.endswith("/itemPublic/getItems"):
                assert params["type"] == 1
                if params.get("distance.radius") == 50:
                    return FakeResp(
                        {
                            "succeeded": True,
                            "totalRowsCount": 1,
                            "data": [
                                {
                                    "id": 1665187,
                                    "itemNumber": 1126,
                                    "title": "Local Welder Cart",
                                    "slug": "local-welder-cart-1665187",
                                    "closesAt": "2026-11-29T01:35:00",
                                    "bidCount": 2,
                                    "bidAmount": 20.0,
                                    "auctionId": 12516,
                                    "auctionTitle": "KC Sale",
                                    "sellerCompanyName": "Wizebuyz",
                                    "auctionLocationSettingCity": "Kansas City",
                                    "auctionLocationSettingStateShortName": "MO",
                                    "parentName": "Tools",
                                    "categoryName": "Welding",
                                    "imageUrlList": [
                                        {"imageThumbnailUrl": "https://cdn.example.com/t1.webp"}
                                    ],
                                }
                            ],
                        }
                    )
                return FakeResp(
                    {
                        "succeeded": True,
                        "totalRowsCount": 3,
                        "data": [
                            {
                                "id": 1665187,
                                "itemNumber": 1126,
                                "title": "Local Welder Cart",
                                "slug": "local-welder-cart-1665187",
                                "closesAt": "2026-11-29T01:35:00",
                                "bidCount": 2,
                                "bidAmount": 20.0,
                                "auctionId": 12516,
                            },
                            {
                                "id": 1688001,
                                "itemNumber": 101,
                                "title": "Remote Shippable Welder",
                                "slug": "remote-shippable-welder-1688001",
                                "closesAt": "2026-11-30T02:00:00",
                                "bidCount": 0,
                                "bidAmount": 5.0,
                                "auctionId": 12602,
                            },
                            {
                                "id": 1688002,
                                "itemNumber": 102,
                                "title": "Remote Pickup Only Welder",
                                "slug": "remote-pickup-only-welder-1688002",
                                "closesAt": "2026-11-30T03:00:00",
                                "bidCount": 1,
                                "bidAmount": 10.0,
                                "auctionId": 12577,
                            },
                        ],
                    }
                )
            if url.endswith("/auctionPublic/getAuctionDetails"):
                aid = str(params["auctionId"])
                ship_map = {
                    "12516": "<p>No shipping</p>",
                    "12602": "<p>Nationwide Shipping is available.</p>",
                    "12577": "<p>Shipping Unavailable</p>",
                }
                return FakeResp({"succeeded": True, "data": {"id": int(aid), "shipping": ship_map[aid]}})
            raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("app.scraper.httpx.AsyncClient", FakeClient)

    items = await scraper.scrape_search_lots(
        keywords="welder",
        zip_code="64108",
        distance_radius=50,
        max_pages=1,
        include_shippable_out_of_range=True,
    )
    assert client_headers[0]["Origin"] == "https://www.equip-bid.com"
    assert client_headers[0]["Referer"] == "https://www.equip-bid.com/"
    assert [it["lot_key"] for it in items] == ["eb:1665187", "eb:1688001"]
    assert items[0]["source"] == "equipbid"
    assert items[0]["current_bid"] == 20.0
    assert items[0]["next_required_bid"] == 22.0
    assert items[0]["shipping_info"] == "No Shipping"
    assert items[0]["category"] == "Tools > Welding"
    assert items[1]["current_bid"] == 0.0
    assert items[1]["next_required_bid"] == 5.0
    assert items[1]["shipping_info"] == "Shipping Available"
    assert items[1]["out_of_range_shippable"] is True
    assert items[1]["url"] == "https://www.equip-bid.com/item/remote-shippable-welder-1688001"


@pytest.mark.asyncio
async def test_scrape_live_auctions_and_single_lot_closed_fallback(monkeypatch):
    class FakeResp:
        def __init__(self, data):
            self._data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, params=None):
            if url.endswith("/master/getBidIncrementSlabs"):
                return FakeResp({"succeeded": True, "data": []})
            if url.endswith("/auctionPublic/getAuctions"):
                return FakeResp(
                    {
                        "succeeded": True,
                        "totalRowsCount": 1,
                        "data": [
                            {
                                "id": 12610,
                                "title": "Vintage & Antiques",
                                "closesAt": "2026-12-04T01:15:00",
                                "statusName": "Active",
                                "itemCount": 125,
                                "city": "Merriam",
                                "state": "Kansas",
                                "slug": "vintage-antiques-12610",
                                "sellerCompanyName": "Endless Nostalgics",
                                "sellerImageUrl": "https://cdn.example.com/logo.png",
                                "imageUrlList": [{"imageThumbnailUrl": "https://cdn.example.com/a.webp"}],
                            }
                        ],
                    }
                )
            if url.endswith("/auctionPublic/getAuctionDetails"):
                return FakeResp(
                    {
                        "succeeded": True,
                        "data": {"id": 12610, "shipping": "<p>Nationwide Shipping is available.</p>"},
                    }
                )
            if url.endswith("/itemPublic/getItemDetails"):
                if params.get("type") == 1:
                    return FakeResp({"succeeded": False, "messages": ["Item not Found"], "data": None})
                return FakeResp(
                    {
                        "succeeded": True,
                        "data": {
                            "id": 1682402,
                            "itemNumber": 55,
                            "title": "Closed Milling Vise",
                            "slug": "closed-milling-vise-1682402",
                            "closesAt": "2026-11-25T01:00:00",
                            "bidCount": 4,
                            "bidAmount": 40.0,
                            "auctionId": 12610,
                            "auctionTitle": "Vintage & Antiques",
                            "sellerCompanyName": "Endless Nostalgics",
                            "auctionLocationSettingCity": "Merriam",
                            "auctionLocationSettingStateShortName": "KS",
                        },
                    }
                )
            raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr("app.scraper.httpx.AsyncClient", FakeClient)

    auctions = await scraper.scrape_live_auctions()
    assert len(auctions) == 1
    assert auctions[0]["source"] == "equipbid"
    assert auctions[0]["auction_id"] == "12610"
    assert auctions[0]["item_count_text"] == "125 Items"
    assert auctions[0]["shipping_info"] == "Shipping Available"
    assert auctions[0]["url"] == "https://www.equip-bid.com/auction/vintage-antiques-12610"

    lot = await scraper.scrape_single_lot("1682402")
    assert lot["lot_key"] == "eb:1682402"
    assert lot["source"] == "equipbid"
    assert lot["current_bid"] == 40.0
    assert lot["next_required_bid"] == 42.0
    assert lot["shipping_info"] == "Shipping Available"
    assert lot["url"] == "https://www.equip-bid.com/item/closed-milling-vise-1682402"


@pytest.mark.asyncio
async def test_scrape_tracked_lot_and_legacy_rejection(monkeypatch):
    fetched_ids = []

    async def fake_single_lot(item_id: str):
        fetched_ids.append(item_id)
        return {"lot_key": f"eb:{item_id}", "source": "equipbid"}

    monkeypatch.setattr("app.scraper.scrape_single_lot", fake_single_lot)

    lot = await scraper.scrape_tracked_lot(
        {
            "lot_key": "eb:1665187",
            "source": "equipbid",
            "internal_lot_id": "1665187",
            "url": "https://www.equip-bid.com/item/headlamp-1665187",
        }
    )
    assert lot["lot_key"] == "eb:1665187"
    assert fetched_ids == ["1665187"]

    # Legacy item has an old internal_lot_id that must NOT be sent to Aeritech API
    with pytest.raises(scraper.LegacyItemError):
        await scraper.scrape_tracked_lot(
            {
                "lot_key": "48391:8143",
                "source": "equipbid",
                "internal_lot_id": "11010591",
                "url": "https://www.equip-bid.com/auction/48391/item/8143",
            }
        )
    assert fetched_ids == ["1665187"]
