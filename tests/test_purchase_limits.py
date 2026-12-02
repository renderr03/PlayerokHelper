from dataclasses import replace
from decimal import Decimal

import pytest
from conftest import binding, order, telegram
from test_external import configure, confirm
from test_telegram_ui import panel as panel

from shopbot.checks import preview_delivery
from shopbot.conversations import Conversations
from shopbot.models import Message, ServiceError, now
from shopbot.purchase_limits import apply, automatic, budget


@pytest.mark.parametrize(
    "price,fee,expected", [(15900, None, 15900), (15900, 10, 14310), (101, 1, 99), (1, 0, 1)]
)
def test_budget_uses_paid_amount_fee_and_rounds_down(app, price, fee, expected):
    _, db, _, _ = app
    db.set("fee_percent", fee)
    assert budget(db, price) == expected


@pytest.mark.parametrize(
    "price,fee", [(0, None), (-1, 0), (True, 0), (100, 100), (100, -1), (1, 99.9), (100, "bad")]
)
def test_unusable_price_or_fee_never_produces_an_unlimited_cap(app, price, fee):
    _, db, _, _ = app
    db.set("fee_percent", fee)
    with pytest.raises(ServiceError):
        budget(db, price)


def test_production_default_is_automatic_and_native_conversion_is_conservative(app):
    _, db, _, _ = app
    db.execute("DELETE FROM settings WHERE key='automatic_purchase_limits'")
    assert automatic(db, "item")
    result = apply(db, {"item_id": "item", "max_cost": 9999999, "max_native": "9999999"}, 10000, 3)
    assert result["max_cost"] == 10000
    assert Decimal(result["max_native"]) * 3 * 100 <= 10000


@pytest.mark.parametrize(
    "price,fee,quote,success", [(10000, None, 10, True), (500, None, 10, False), (10000, 20, 90, False)]
)
async def test_kosell_checks_actual_paid_budget_without_manual_limit(app, price, fee, quote, success):
    engine, db, market, kosell = app
    db.set("automatic_purchase_limits", True)
    db.set("fee_percent", fee)
    binding(db, max_cost=0)
    kosell.price = quote
    deal = order(engine, market, price=price)
    await engine.process(deal.id)
    await engine.flush(telegram)
    assert len(kosell.rents) == int(success)
    if success:
        assert engine.order(deal.id)["stage"] == "delivered"


async def automatic_external(app, preset="vingboost", price=40000):
    engine, db, market, _ = app
    db.set("automatic_purchase_limits", True)
    supplier, pid = configure(engine, "split" if preset == "split_usd" else preset)
    if preset == "split_usd":
        supplier.currency = "USD"
        db.execute("UPDATE external_bindings SET currency='USD',payment_method='usdt_balance'")
    db.execute("UPDATE bindings SET max_cost=0")
    db.execute("UPDATE external_bindings SET max_native='0'")
    deal = order(engine, market, price=price)
    await engine.process(deal.id)
    destination = "@recipient_user" if preset.startswith("split") else "https://t.me/channel_test"
    await Conversations(engine).handle(Message("recipient", deal.chat_id, deal.buyer_id, destination, now()))
    token = db.one("SELECT confirmation FROM provider_orders")["confirmation"]
    return engine, db, market, supplier, deal, token


@pytest.mark.parametrize("preset", ["vingboost", "split", "split_usd"])
async def test_external_purchase_and_poll_work_with_automatic_caps(app, preset):
    engine, db, market, supplier, deal, token = await automatic_external(app, preset)
    assert token
    await confirm(engine, deal, token)
    await engine.process(deal.id)
    assert len(supplier.creates) == 1
    snapshot = db.one("SELECT snapshot FROM provider_orders")["snapshot"]
    import json

    saved = json.loads(db.decrypt(snapshot))
    assert saved["max_cost"] == 40000
    supplier.state = "completed"
    db.execute("UPDATE provider_orders SET next_poll=0")
    await engine.external.tick()
    await engine.flush(telegram)
    assert engine.order(deal.id)["stage"] == "delivered"
    assert len(supplier.creates) == 1


async def test_stars_above_revenue_never_creates_a_purchase(app):
    engine, db, market, supplier, deal, token = await automatic_external(app, "split", 10000)
    assert token is None and not supplier.creates


async def test_final_paid_amount_is_checked_again_before_external_debit(app):
    engine, db, market, supplier, deal, token = await automatic_external(app)
    # SMM quote is 1 RUB. The immutable stored sale was 400 RUB, but
    # a fresh API read now reports only 0.50 RUB.
    market.deals[deal.id] = replace(deal, price=50)
    await confirm(engine, deal, token)
    assert not supplier.creates


async def test_ambiguous_auto_purchase_is_not_repeated(app):
    engine, db, market, supplier, deal, token = await automatic_external(app)
    supplier.lost = True
    await confirm(engine, deal, token)
    await engine.process(deal.id)
    engine.recover()
    await engine.process(deal.id)
    assert len(supplier.creates) == 1
    assert db.one("SELECT state FROM provider_orders")["state"] == "review"


async def test_preview_does_not_require_a_manual_ceiling_or_display_it(app):
    engine, db, market, _ = app
    db.set("automatic_purchase_limits", True)
    binding(db, max_cost=0)
    result = await preview_delivery(engine, "item1")
    assert not result.issues
    assert "Лимит закупки" not in result.text(engine.expiry)
    assert not market.sends


@pytest.mark.parametrize("price", [None, "invalid"])
async def test_missing_listing_price_stops_before_supplier_purchase(app, price):
    engine, db, market, kosell = app
    db.set("automatic_purchase_limits", True)
    binding(db, max_cost=0)
    market.items["item1"] = {"id": "item1", "price": price, "user": {"id": "seller"}}
    with pytest.raises(ServiceError, match="purchase_price_unavailable"):
        await engine.purchase_binding(db.one("SELECT * FROM bindings"))
    assert not kosell.rents and not market.sends


@pytest.mark.parametrize(
    "state,cost,release",
    [
        ("processing", 50000, False),
        ("review", 100, False),
        ("partial", 100, False),
        ("processing", 100, True),
    ],
)
async def test_background_removes_old_ceiling_hold_only_after_expenses_are_safe(app, state, cost, release):
    from shopbot.listings import Listings

    engine, db, market, supplier, deal, token = await automatic_external(app)
    await confirm(engine, deal, token)
    db.execute("UPDATE bindings SET paused=1,max_cost=1")
    db.execute("UPDATE provider_orders SET state=?,cost_rub=?,cost_known=0", (state, cost))
    # Provider amounts can be known before the final charge is confirmed.
    db.execute("UPDATE orders SET cost=100")
    db.set("delivery_hold:" + deal.item_id, "limits")
    row = db.one("SELECT * FROM bindings")
    await Listings(engine).availability(row, {}, None, {})
    assert bool(db.one("SELECT paused FROM bindings")["paused"]) != release


@pytest.mark.parametrize("mode", ["kosell", "smm", "stars"])
async def test_product_cards_do_not_show_price_thresholds_or_explain_internal_calculation(panel, mode):
    ui, session, send = panel
    if mode == "kosell":
        binding(ui.db)
    else:
        configure(ui.engine, "split" if mode == "stars" else "vingboost")
    rid = ui.db.one("SELECT rowid rid FROM bindings")["rid"]
    await send(callback=f"product:delivery:{rid}")
    text = session.calls[-1].text
    keys = str(session.calls[-1].reply_markup)
    assert "Лимит" not in text and "max_cost" not in keys and "max_native" not in keys
    assert "рассчитывается" not in text and "порог" not in text.lower()
