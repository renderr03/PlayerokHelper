import hashlib
import hmac
import json
from datetime import datetime
from urllib.parse import urlencode

import httpx
import pytest
from aiogram.methods import SendMessage
from aiohttp.test_utils import TestClient, TestServer
from conftest import binding, order
from openpyxl import load_workbook
from test_telegram_ui import callbacks
from test_telegram_ui import panel as panel  # noqa: F401

from shopbot import margins
from shopbot.analytics import Analytics
from shopbot.listings import Listings
from shopbot.littlefox import LittleFox, total_kopeks, unit_price_kopeks
from shopbot.models import ServiceError, now
from shopbot.webapp import create_app, verify_init_data


def make_init_data(bot_token: str, user_id: int, *, auth_date: int | None = None, name: str = "Admin") -> str:
    ts = int(now()) if auth_date is None else int(auth_date)
    payload = {
        "auth_date": str(ts),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": name}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(payload.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    payload["hash"] = hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(payload)


def test_littlefox_wholesale_tiers():
    prod = {
        "id": 42,
        "price_kopeks": 1500,
        "wholesale_tiers": [
            {"min_quantity": 5, "unit_price_kopeks": 1200},
            {"min_quantity": 10, "unit_price_kopeks": 1000},
        ],
    }
    assert unit_price_kopeks(prod, 1) == 1500
    assert unit_price_kopeks(prod, 5) == 1200
    assert total_kopeks(prod, 6) == 7200
    assert unit_price_kopeks(prod, 10) == 1000
    assert total_kopeks(prod, 10) == 10000


async def test_littlefox_client_requests_and_errors():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.method,
                request.url.path,
                request.headers.get("Authorization"),
                request.headers.get("Idempotency-Key"),
            )
        )
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={"ok": True, "data": {"balance": "540.00", "held": "10.00"}})
        if request.url.path.endswith("/orders") and request.method == "POST":
            return httpx.Response(402, json={"ok": False, "error": {"code": "insufficient_balance"}})
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": {
                    "items": [{"id": 1, "name": "Key", "price_kopeks": 500, "available": True, "stock": 3}],
                    "has_more": False,
                },
            },
        )

    client = LittleFox(
        "https://littlefox-api.ru/api/v1", "secret_key_123", transport=httpx.MockTransport(handler)
    )
    try:
        me = await client.me()
        assert me["balance"] == "540.00"
        prods = await client.all_products()
        assert len(prods) == 1
        with pytest.raises(ServiceError) as exc:
            await client.create_order(1, 2, 1000, "ord-1", "playerok:lf:ord-1")
        assert exc.value.code == "littlefox_insufficient_balance"
        assert seen[0][2] == "Bearer secret_key_123"
        assert seen[2][3] == "playerok:lf:ord-1"
    finally:
        await client.close()


async def test_littlefox_engine_fulfillment_and_polling(app):
    engine, db, market, _ = app
    calls = []

    get_order_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_order_calls
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/me"):
            return httpx.Response(
                200,
                json={"ok": True, "data": {"balance": "500.00", "balance_kopeks": 50000, "held": "0.00"}},
            )
        if request.url.path.endswith("/products/77"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "id": 77,
                        "name": "VPN 1m",
                        "price_kopeks": 2500,
                        "available": True,
                        "stock": 10,
                        "stock_unlimited": False,
                        "wholesale_tiers": [{"min_quantity": 2, "unit_price_kopeks": 2000}],
                    },
                },
            )
        if request.url.path.endswith("/orders") and request.method == "POST":
            body = json.loads(request.content.decode())
            assert body["quantity"] == 2
            assert body["max_total_kopeks"] == 15000
            return httpx.Response(
                201,
                json={
                    "ok": True,
                    "data": {
                        "id": "lf-ord-99",
                        "status": "processing",
                        "total_kopeks": 4000,
                    },
                },
            )
        if request.url.path.endswith("/orders/lf-ord-99"):
            get_order_calls += 1
            if get_order_calls == 1:
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "data": {"id": "lf-ord-99", "status": "processing", "total_kopeks": 4000},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "id": "lf-ord-99",
                        "status": "delivered",
                        "total_kopeks": 4000,
                        "charged_kopeks": 4000,
                        "delivery_data": "CODE-AAA-111\nCODE-BBB-222",
                    },
                },
            )
        return httpx.Response(404, json={"ok": False, "error": {"code": "not_found"}})

    lf = LittleFox("https://littlefox-api.ru/api/v1", "lf_key_test", transport=httpx.MockTransport(handler))
    engine.littlefox = lf
    db.set("fee_percent", 10)
    db.execute(
        "INSERT INTO bindings(item_id,module,fulfillment,title,product_id,hours,max_cost,quantity) "
        "VALUES ('item1','stock','littlefox','VPN x2',77,1,15000,2)"
    )
    deal = order(engine, market, price=20000)
    await engine.process(deal.id)
    row = engine.order(deal.id)
    assert row["stage"] == "lf_polling"
    assert row["rental_uid"] == "lf-ord-99"

    db.set("retry:" + deal.id, now() - 1)
    await engine.process(deal.id)
    await engine.flush(lambda *_a: None)
    row = engine.order(deal.id)
    assert row["stage"] == "delivered"
    assert row["cost"] == 4000
    assert any("CODE-AAA-111" in m.text and "CODE-BBB-222" in m.text for m in market.history)


async def test_smart_promotion_peak_hours_and_tail_budget(app, monkeypatch):
    engine, db, market, _ = app
    db.set("admins", [42])
    db.set("paid_enabled", True)
    db.set("action_limit", 5000)
    db.set("daily_budget", 5000)
    db.set("promo_peak_enabled", True)
    db.set("promo_peak_start", 10)
    db.set("promo_peak_end", 22)
    binding(db, module="stock", auto_bump=1, bump_interval=60)
    db.add_stock("item1", ["KEY-1"], 500)
    market.tier_price = 20

    class FakeDT:
        hour = 3

        @classmethod
        def now(cls, tz=None):
            return cls()

        def date(self):
            return datetime(2026, 12, 9).date()

    monkeypatch.setattr("shopbot.listings.datetime", FakeDT)
    listings = Listings(engine)
    await listings.tick()
    assert not db.all("SELECT * FROM listing_actions")

    # Inside peak hours -> bump runs
    FakeDT.hour = 15
    await listings.tick()
    assert len(db.all("SELECT * FROM listing_actions")) == 1

    # Simulate spent > 0 leaving tail smaller than action cost -> single budget_done alert, not per-lot skip
    day = "2026-12-09"
    db.execute(
        "INSERT INTO expenses VALUES ('e-tail',NULL,'item1','bump',4500,'paid',?,?)",
        (day, now()),
    )
    await listings.action(
        db.one("SELECT * FROM bindings WHERE item_id='item1'"), market.items["item1"], "bump"
    )
    outbox = db.all("SELECT dedup FROM outbox")
    assert any(f"budget_done:{day}" in r["dedup"] for r in outbox)
    assert not any("budget:2026-12-09:item1:bump" in r["dedup"] for r in outbox)


def test_margin_cost_jump_and_recommended_price(app):
    engine, db, _, _ = app
    db.set("admins", [42])
    db.set("fee_percent", 10)
    db.set("margin_alert_percent", 15)
    b = {
        "item_id": "lf1",
        "module": "stock",
        "fulfillment": "littlefox",
        "title": "Steam Key",
        "product_id": 10,
        "quantity": 1,
        "margin_min": None,
    }
    item = {"id": "lf1", "price": 100}
    lf_prods = {10: {"id": 10, "price_kopeks": 5000}}
    margins.record(engine, b, item, {}, lf_products=lf_prods)
    snap1 = db.get("margin:lf1")
    assert snap1["cost"] == 5000
    assert snap1["margin"] == 4000
    assert snap1["margin_pct"] == 40.0

    # Supplier cost jumps +70% (5000 -> 8500): fee 1000 + cost 8500 => margin 500 (5% < 15%)
    lf_prods[10]["price_kopeks"] = 8500
    margins.record(engine, b, item, {}, lf_products=lf_prods)
    snap2 = db.get("margin:lf1")
    assert snap2["margin"] == 500
    assert snap2["recommended_price"] == 11400  # ceil(8500 / 0.75) to nearest ruble = 114 RUB
    dedups = [r["dedup"] for r in db.all("SELECT dedup FROM outbox")]
    assert any("cost_jump:lf1" in d for d in dedups)
    assert any("margin:lf1" in d for d in dedups)


def test_honest_per_lot_pnl_roi_and_excel_export(app, tmp_path):
    engine, db, market, _ = app
    db.set("fee_percent", 10)
    binding(db, item_id="item1", title="PS Plus 12m")
    db.execute(
        "INSERT INTO orders(id,item_id,buyer_id,buyer_name,chat_id,market_status,created_at,price,title,module,stage,cost,delivered_at,updated_at) "
        "VALUES ('o1','item1','b1','Alex','c1','CONFIRMED',?,100000,'PS Plus 12m','stock','delivered',60000,?,?)",
        (now() - 100, now() - 50, now() - 50),
    )
    db.execute(
        "INSERT INTO expenses VALUES ('ex1',NULL,'item1','bump',10000,'paid','2026-12-09',?)",
        (now() - 40,),
    )
    db.execute(
        "INSERT INTO listing_actions VALUES ('la1','item1','bump','done',10000,'t1',?,'')",
        (now() - 40,),
    )
    analytics = Analytics(db)
    rows = analytics.by_item()
    assert len(rows) == 1
    r = rows[0]
    assert r["gross"] == 100000
    assert r["commission"] == 10000
    assert r["cost"] == 60000
    assert r["promotion"] == 10000
    assert r["net_profit"] == 20000
    assert r["margin_pct"] == 20.0
    assert r["promo_share_pct"] == 10.0

    roi = analytics.promotion_roi(7)
    assert roi["total_promo"] == 10000
    assert roi["total_profit"] == 20000
    assert roi["roi_pct"] == 200.0

    xlsx_path = analytics.export(tmp_path / "report.xlsx")
    wb = load_workbook(xlsx_path)
    assert "P&L по лотам" in wb.sheetnames
    ws = wb["P&L по лотам"]
    assert ws.cell(2, 12).value == 20000


def test_webapp_verify_init_data_security():
    token = "123456:ABC-DEF-TEST-TOKEN"
    admins = {42}
    valid = make_init_data(token, 42)
    assert verify_init_data(valid, token, admins)["id"] == 42
    assert verify_init_data(valid.replace("Admin", "Evil"), token, admins) is None
    assert verify_init_data(make_init_data(token, 999), token, admins) is None
    assert verify_init_data(make_init_data(token, 42, auth_date=int(now()) - 90000), token, admins) is None


async def test_webapp_endpoints_auth_and_sanitization(app):
    engine, db, _, _ = app
    token = "123456:WEBAPP-TEST"
    db.set("fee_percent", 10)
    db.set("littlefox_token", db.encrypt("SUPER_SECRET_LF_TOKEN"))
    binding(db, item_id="item1", module="stock", title="Game Key")
    db.add_stock("item1", ["KEY-111"], 500)

    webapp = create_app(engine, token, {42})
    async with TestClient(TestServer(webapp)) as client:
        res_health = await client.get("/api/health")
        assert res_health.status == 200

        res_html = await client.get("/")
        assert res_html.status == 200
        assert "PlayerokHelper" in await res_html.text()

        # Unauthorized without initData
        assert (await client.get("/api/overview")).status == 401

        hdr = {"X-Telegram-Init-Data": make_init_data(token, 42)}
        ov = await client.get("/api/overview?days=7", headers=hdr)
        assert ov.status == 200
        ov_body = await ov.text()
        assert "SUPER_SECRET_LF_TOKEN" not in ov_body

        # Pause toggle
        p_res = await client.post("/api/store/pause", json={"paused": True}, headers=hdr)
        assert p_res.status == 200 and db.get("paused") is True

        # Product update + bulk stock
        u_res = await client.post(
            "/api/products/item1",
            json={"enabled": True, "auto_bump": True, "bump_interval": 1800},
            headers=hdr,
        )
        assert u_res.status == 200
        assert db.one("SELECT auto_bump, bump_interval FROM bindings WHERE item_id='item1'")["auto_bump"] == 1

        s_res = await client.post(
            "/api/products/item1/stock",
            json={"lines": "KEY-222\nKEY-333", "cost": 600},
            headers=hdr,
        )
        s_json = await s_res.json()
        assert s_json["added"] == 2 and s_json["free"] == 3

        sup_res = await client.get("/api/suppliers", headers=hdr)
        sup_text = await sup_res.text()
        assert "SUPER_SECRET_LF_TOKEN" not in sup_text


async def test_new_v080_telegram_screens(panel):
    ui, session, send = panel
    ui.db.set("profile", {"username": "demo_shop"})
    ui.db.set("fee_percent", 10)
    ui.db.set("webapp_url", "https://panel.example.com")
    binding(ui.db, item_id="item1", module="stock", title="Demo Key")

    await send("/start")
    main_markup = session.calls[-1].reply_markup
    assert len(main_markup.inline_keyboard) <= 8
    assert any(
        btn.web_app and btn.web_app.url == "https://panel.example.com"
        for row in main_markup.inline_keyboard
        for btn in row
    )

    for cb in (
        "menu:plugins",
        "lf:home",
        "lf:lots",
        "analytics:pnl:7",
        "v6:margins",
        "promotion",
        "promo:roi:7",
        "webapp:home",
    ):
        await send(callback=cb)
        msg = session.calls[-1]
        assert msg.parse_mode == "HTML"
        assert "Откройте действие заново" not in msg.text
        assert callbacks(msg)


async def test_order_confirmed_and_refund_send_new_push_messages(panel):
    ui, session, _ = panel
    deal = order(ui.engine, ui.engine.market)
    initial_id = await ui.send_admin("42", "fallback", deal.id, "card:order:new")
    confirmed_id = await ui.send_admin("42", "fallback", deal.id, "card:order:confirmed")
    assert confirmed_id != initial_id
    assert isinstance(session.calls[-1], SendMessage)
    refund_id = await ui.send_admin("42", "fallback", deal.id, "card:order:refund")
    assert refund_id not in {initial_id, confirmed_id}
    assert isinstance(session.calls[-1], SendMessage)
