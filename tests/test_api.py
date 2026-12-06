"""Integration tests for FastAPI endpoints, search execution, and closing-soon alerts."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import config, database
from app.main import app


def test_full_api_workflow(monkeypatch, tmp_path):
    db_file = str(tmp_path / "api_test.db")
    monkeypatch.setattr(config, "DATABASE_PATH", db_file)

    soon_utc = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def fake_scrape_search_lots(**kwargs):
        return [
            {
                "lot_key": "eb:11008830",
                "auction_id": "12652",
                "lot_number": "1051",
                "internal_lot_id": "11008830",
                "title": "Miller Millermatic 211 Welder",
                "url": "https://www.equip-bid.com/item/miller-millermatic-211-welder-11008830",
                "image_url": "https://cdn.example.com/a.jpg",
                "current_bid": 150.0,
                "next_required_bid": 155.0,
                "high_bidder": "",
                "auction_title": "Industrial Auction",
                "affiliate": "Agent 86",
                "location": "Wichita, KS",
                "category": "Metal Fabrication",
                "shipping_info": "No Shipping",
                "closing_time_raw": "Today",
                "closing_at": soon_utc,
                "time_remaining_raw": "2h 0m",
            },
            {
                "lot_key": "eb:11008831",
                "auction_id": "12652",
                "lot_number": "1052",
                "internal_lot_id": "11008831",
                "title": "Broken Welder Parts Only",
                "url": "https://www.equip-bid.com/item/broken-welder-parts-only-11008831",
                "image_url": "",
                "current_bid": 20.0,
                "next_required_bid": 25.0,
                "high_bidder": "",
                "auction_title": "Industrial Auction",
                "affiliate": "Agent 86",
                "location": "Wichita, KS",
                "category": "Metal Fabrication",
                "shipping_info": "",
                "closing_time_raw": "Today",
                "closing_at": soon_utc,
                "time_remaining_raw": "2h 0m",
            },
        ]

    monkeypatch.setattr("app.scraper.scrape_search_lots", fake_scrape_search_lots)

    with TestClient(app) as client:
        # Health & stats
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        # Create saved search with run_immediately=True
        resp = client.post(
            "/api/searches",
            json={
                "name": "Miller Welders",
                "keywords": "welder",
                "exclude_words": "broken, parts",
                "max_bid": 300,
                "zip_code": "67214",
                "distance_radius": 50,
                "closing_soon_hours": 4.0,
                "alert_on_new": True,
                "run_immediately": True,
            },
        )
        assert resp.status_code == 201
        created = resp.json()
        assert created["last_run_result"]["matched"] == 1
        assert created["last_run_result"]["new_alerts"] == 1
        assert created["last_run_result"]["closing_alerts"] == 1
        search_id = created["id"]

        # Verify matched items list & unread stats
        items_resp = client.get("/api/items")
        assert items_resp.status_code == 200
        items = items_resp.json()
        assert len(items) == 1
        item_id = items[0]["id"]
        assert items[0]["is_read"] is False

        stats = client.get("/api/stats").json()
        assert stats["unread_count"] == 1
        assert stats["closing_soon_count"] == 1

        # Watch, mark read, dismiss
        assert client.post(f"/api/items/{item_id}/watch", json={"value": True}).json()["is_watched"] is True
        assert client.post(f"/api/items/{item_id}/read", json={"value": True}).json()["is_read"] is True
        assert client.get("/api/stats").json()["unread_count"] == 0

        # Alerts log should have 2 entries (new_item + closing_soon)
        alerts = client.get("/api/alerts").json()
        assert len(alerts) == 2
        assert {a["alert_type"] for a in alerts} == {"new_item", "closing_soon"}

        # Channel CRUD
        ch = client.post(
            "/api/channels",
            json={"name": "My Discord", "channel_type": "discord", "config": {"webhook_url": "https://example.com"}},
        ).json()
        assert len(client.get("/api/channels").json()) == 1
        assert client.delete(f"/api/channels/{ch['id']}").status_code == 200

        # Delete saved search
        assert client.delete(f"/api/searches/{search_id}").status_code == 200


def test_site_settings_and_search_defaults(monkeypatch, tmp_path):
    db_file = str(tmp_path / "settings_test.db")
    monkeypatch.setattr(config, "DATABASE_PATH", db_file)

    captured_lot_calls = []
    captured_auction_calls = []

    async def fake_scrape_search_lots(**kwargs):
        captured_lot_calls.append(kwargs)
        return [
            {
                "lot_key": "eb:9001101",
                "auction_id": "9001",
                "lot_number": "101",
                "title": "DeWalt 20V Impact Driver",
                "url": "https://www.equip-bid.com/item/dewalt-20v-impact-driver-9001101",
                "current_bid": 45.0,
            },
            {
                "lot_key": "eb:9001102",
                "auction_id": "9001",
                "lot_number": "102",
                "title": "DeWalt 20V Impact Driver Damaged Box",
                "url": "https://www.equip-bid.com/item/dewalt-20v-impact-driver-damaged-box-9001102",
                "current_bid": 25.0,
            },
        ]

    async def fake_scrape_live_auctions(**kwargs):
        captured_auction_calls.append(kwargs)
        return []

    monkeypatch.setattr("app.scraper.scrape_search_lots", fake_scrape_search_lots)
    monkeypatch.setattr("app.scraper.scrape_live_auctions", fake_scrape_live_auctions)

    with TestClient(app) as client:
        defaults = client.get("/api/settings").json()
        assert defaults["default_zip_code"] == ""
        assert defaults["default_distance_radius"] == -1
        assert defaults["include_shippable_out_of_range"] is True
        assert "enable_legacy_equipbid" not in defaults
        assert "enable_ebauction" not in defaults

        updated = client.put(
            "/api/settings",
            json={
                "default_zip_code": " 64108 ",
                "default_distance_radius": 50,
                "global_exclude_words": "damaged",
                "default_check_interval_minutes": 15,
                "default_closing_soon_hours": 6.0,
                "include_shippable_out_of_range": False,
            },
        ).json()
        assert updated["default_zip_code"] == "64108"
        assert updated["default_distance_radius"] == 50
        assert updated["global_exclude_words"] == "damaged"
        assert updated["include_shippable_out_of_range"] is False

        created = client.post(
            "/api/searches",
            json={
                "name": "KC DeWalt",
                "keywords": "dewalt",
                "run_immediately": True,
            },
        ).json()
        assert created["check_interval_minutes"] == 15
        assert created["closing_soon_hours"] == 6.0
        assert created["include_shippable_out_of_range"] is False
        assert created["last_run_result"]["matched"] == 1
        assert captured_lot_calls[-1]["zip_code"] == "64108"
        assert captured_lot_calls[-1]["distance_radius"] == 50
        assert captured_lot_calls[-1]["include_shippable_out_of_range"] is False

        client.get("/api/live-auctions")
        assert captured_auction_calls[-1]["zip_code"] == "64108"
        assert captured_auction_calls[-1]["distance_radius"] == 50
        assert captured_auction_calls[-1]["include_shippable_out_of_range"] is False

        client.get("/api/live-auctions?use_defaults=false&include_shippable_out_of_range=true")
        assert captured_auction_calls[-1]["zip_code"] == ""
        assert captured_auction_calls[-1]["distance_radius"] == -1
        assert captured_auction_calls[-1]["include_shippable_out_of_range"] is True


def test_add_manual_item_from_url(monkeypatch, tmp_path):
    db_file = str(tmp_path / "manual_url_test.db")
    monkeypatch.setattr(config, "DATABASE_PATH", db_file)

    async def fake_scrape_single_lot(item_id: str):
        return {
            "lot_key": f"eb:{item_id}",
            "source": "equipbid",
            "auction_id": "12516",
            "lot_number": "1126" if item_id == "1665187" else "6003",
            "internal_lot_id": item_id,
            "title": "AMD Desktop Processor Ryzen 3 4100" if item_id == "1700001" else "LED Headlamp",
            "url": f"https://www.equip-bid.com/item/lot-{item_id}",
            "image_url": "https://cdn.example.com/cpu.jpg",
            "current_bid": 6.0,
            "next_required_bid": 7.0,
            "high_bidder": "",
            "auction_title": "KC Market House",
            "affiliate": "KC Market House",
            "location": "Blue Springs, MO",
            "category": "Retail Goods > Pc",
            "shipping_info": "Shipping Available" if item_id == "1700001" else "No Shipping",
            "closing_time_raw": "11/28/2026 7:35 PM CST",
            "closing_at": "2026-11-29T01:35:00Z",
            "time_remaining_raw": "5h 00m",
        }

    monkeypatch.setattr("app.scraper.scrape_single_lot", fake_scrape_single_lot)

    with TestClient(app) as client:
        bad = client.post("/api/items/from-url", json={"url": "https://example.com/not-equipbid"})
        assert bad.status_code == 400

        legacy_bad = client.post(
            "/api/items/from-url",
            json={"url": "https://www.equip-bid.com/auction/48423/item/12963"},
        )
        assert legacy_bad.status_code == 400

        res = client.post(
            "/api/items/from-url",
            json={
                "url": "https://www.equip-bid.com/item/ryzen-cpu-1700001\nhttps://www.ebauction.com/item/led-headlamp-1665187",
                "watch": True,
            },
        )
        assert res.status_code == 201
        body = res.json()
        assert body["count"] == 2
        assert body["items"][0]["is_watched"] is True
        assert body["items"][0]["source"] == "equipbid"
        assert body["items"][0]["url"] == "https://www.equip-bid.com/item/lot-1700001"
        assert body["items"][0]["shipping_info"] == "Shipping Available"
        assert body["items"][1]["source"] == "equipbid"
        assert body["items"][1]["url"] == "https://www.equip-bid.com/item/lot-1665187"
        assert body["items"][1]["shipping_info"] == "No Shipping"

        manual_items = client.get("/api/items?manual_only=true").json()
        assert len(manual_items) == 2
        assert {i["lot_key"] for i in manual_items} == {"eb:1700001", "eb:1665187"}


def test_init_db_migrates_ebauction_urls_to_equipbid(tmp_path):
    import sqlite3

    db_file = str(tmp_path / "migrate_ebauction.db")
    database.init_db(db_file)

    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            INSERT INTO matched_items (
                lot_key, source, auction_id, lot_number, internal_lot_id,
                title, url, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "eb:1673958",
                "ebauction",
                "12553",
                "15530",
                "1673958",
                "Laminate Workstation Cabinet",
                "https://www.ebauction.com/item/laminate-workstation-cabinet-1673958",
                "2026-11-28T10:00:00Z",
                "2026-11-28T10:00:00Z",
            ),
        )
        conn.execute(
            """
            INSERT INTO alert_logs (
                alert_type, title, message, item_url, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "new_item",
                "New Match",
                "Msg",
                "https://www.ebauction.com/item/laminate-workstation-cabinet-1673958",
                "success",
                "2026-11-28T10:00:00Z",
            ),
        )
        conn.execute(
            """
            INSERT INTO saved_searches (name, keywords, source, created_at)
            VALUES (?, ?, ?, ?)
            """,
            ("Test", "welder", "ebauction", "2026-11-28T10:00:00Z"),
        )

    database.init_db(db_file)

    items = database.list_items(db_path=db_file)
    assert len(items) == 1
    assert items[0]["lot_key"] == "eb:1673958"
    assert items[0]["source"] == "equipbid"
    assert items[0]["url"] == "https://www.equip-bid.com/item/laminate-workstation-cabinet-1673958"

    alerts = database.list_alert_logs(db_path=db_file)
    assert alerts[0]["item_url"] == "https://www.equip-bid.com/item/laminate-workstation-cabinet-1673958"

    searches = database.list_searches(db_path=db_file)
    assert searches[0]["source"] == "equipbid"
