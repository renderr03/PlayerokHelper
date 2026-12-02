import json
from copy import deepcopy
from dataclasses import replace

import httpx
import pytest
from conftest import binding, order, telegram
from test_external import configure, confirm
from test_telegram_ui import panel as panel

from shopbot.conversations import Conversations
from shopbot.engine import Engine
from shopbot.maintenance import workflow_diagnostics
from shopbot.models import Message, ServiceError, now, utc
from shopbot.playerok import Playerok

ORIGINAL = "1f1ed534-1ebd-68c0-2de6-0c0a6e5731be"
SNAPSHOT = "1f1ee666-e2db-6480-8b81-5c33fc5731aa"
ORDER = "1f1ee665-a253-69e0-1e3d-8dd55acb85a7"
TITLE = "🔥 +2 000 реакций и просмотров на посты в Телеграм-канале | Накрутка"


def snapshot_shop(engine, market, *, slug=False):
    supplier, pid = configure(engine, "vingboost", item_id=ORIGINAL)
    engine.db.execute("UPDATE external_bindings SET quantity=2000,max_native='20'")
    item = {
        "id": ORIGINAL,
        "name": TITLE,
        "description": "Описание услуги, регион и условия.",
        "user": {"id": "seller"},
        "game": {"id": "telegram", "name": "Telegram"},
        "category": {"id": "social", "name": "Услуги"},
        "attachments": [{"id": "cover"}],
        "status": "APPROVED",
        "price": 159,
        "slug": "original-slug",
    }
    market.items[ORIGINAL] = item

    async def own_items():
        for value in list(market.items.values()):
            yield value

    async def by_slug(value):
        return item if slug else {**item, "id": SNAPSHOT}

    market.own_items = own_items
    market.item_by_slug = by_slug
    identity = {
        "seller": "seller",
        "game": "telegram",
        "category": "social",
        "description": item["description"],
        "attachments": ["cover"],
        "slug": "purchase-slug",
    }
    deal = order(
        engine,
        market,
        ORDER,
        item_id=SNAPSHOT,
        title=TITLE,
        price=15900,
        game="Telegram",
        category="Услуги",
        item_identity=identity,
    )
    return deal, supplier, pid


@pytest.mark.parametrize("slug", [False, True])
async def test_realistic_purchase_snapshot_resolves_and_smm_delivers_once(app, slug):
    engine, db, market, _ = app
    deal, supplier, _ = snapshot_shop(engine, market, slug=slug)
    assert engine.order(deal.id)["stage"] == "ignored"
    await engine.poll_orders()
    row = engine.order(deal.id)
    assert row["item_id"] == ORIGINAL and row["stage"] == "external_wait" and row["module"] == "smm"
    assert db.one("SELECT count(*) n FROM bindings")["n"] == 1
    diagnostics = workflow_diagnostics(db)["orders"][0]
    assert diagnostics["snapshot_item_id"] == SNAPSHOT and diagnostics["binding_resolution"] == "resolved"
    await Conversations(engine).handle(
        Message("link", deal.chat_id, deal.buyer_id, "https://t.me/channel_test", now())
    )
    token = db.one("SELECT confirmation FROM provider_orders")["confirmation"]
    assert token
    await confirm(engine, deal, token)
    await engine.poll_orders()
    assert len(supplier.creates) == 1 and supplier.creates[0]["quantity"] == "2000"
    supplier.state = "completed"
    db.execute("UPDATE provider_orders SET next_poll=0")
    await engine.external.tick()
    await engine.flush(telegram)
    assert engine.order(deal.id)["stage"] == "delivered"
    market.deals[deal.id] = replace(deal, status="CONFIRMED", rating=5, review_text="Спасибо!")
    db.set("checked:" + deal.id, 0)
    await engine.poll_orders()
    assert len(supplier.creates) == 1
    assert engine.order(deal.id)["market_status"] == "CONFIRMED"
    restarted = Engine(db, market, engine.kosell)
    assert (await restarted.fetch_deal(deal.id)).item_id == ORIGINAL
    assert "Описание услуги" not in json.dumps(workflow_diagnostics(db), ensure_ascii=False)


@pytest.mark.parametrize(
    "case",
    [
        "duplicate",
        "unconfigured_duplicate",
        "seller",
        "game",
        "category",
        "description",
        "attachment",
        "title",
        "incomplete",
        "network",
        "historical",
        "confirmed",
        "refunded",
        "problem",
        "footprint",
    ],
)
async def test_snapshot_cannot_select_an_ambiguous_or_different_product(app, case):
    engine, db, market, _ = app
    deal, supplier, _ = snapshot_shop(engine, market)
    item = market.items[ORIGINAL]
    if case in {"duplicate", "unconfigured_duplicate"}:
        other = deepcopy(item)
        other["id"] = "other"
        market.items["other"] = other
        if case == "duplicate":
            binding(db, item_id="other", module="stock")
    elif case in {"seller", "game", "category"}:
        key = "user" if case == "seller" else case
        item[key]["id"] = "another"
    elif case == "description":
        item["description"] = "Другая услуга"
    elif case == "attachment":
        item["attachments"] = [{"id": "another"}]
    elif case == "title":
        item["name"] = TITLE.replace("2 000", "1 000")
    elif case == "incomplete":
        deal = replace(deal, item_identity=None)
    elif case == "network":

        async def broken():
            raise ServiceError("playerok_network")
            yield

        market.own_items = broken
    elif case == "historical":
        deal = replace(deal, created_at=now() - 86400)
    elif case in {"confirmed", "refunded"}:
        deal = replace(deal, status="CONFIRMED" if case == "confirmed" else "ROLLED_BACK")
    elif case == "problem":
        deal = replace(deal, problem=True)
    elif case == "footprint":
        db.execute("UPDATE orders SET cost=1")
    market.deals[deal.id] = deal
    fresh = await engine.fetch_deal(deal.id)
    assert fresh.item_id == SNAPSHOT and not fresh.snapshot_item_id
    engine.accept(fresh)
    assert engine.order(deal.id)["stage"] in {"ignored", "cancelled"}
    assert not db.get("order_binding:" + deal.id) and not supplier.creates


async def test_snapshot_resolver_recovers_after_transient_read_failure(app):
    engine, db, market, _ = app
    deal, _, _ = snapshot_shop(engine, market)
    healthy = market.own_items

    async def broken():
        raise ServiceError("playerok_network")
        yield

    market.own_items = broken
    assert (await engine.fetch_deal(deal.id)).item_id == SNAPSHOT
    market.own_items = healthy
    db.set("binding_resolution:" + deal.id, {"at": now() - 61})
    await engine.poll_orders()
    assert engine.order(deal.id)["item_id"] == ORIGINAL


def test_automatic_delivery_migration_keeps_financial_holds_and_store_pause(app):
    engine, db, market, _ = app
    binding(db, module="stock", item_id="manual", paused=1)
    binding(db, module="stock", item_id="expensive", max_cost=100, paused=1)
    binding(db, module="stock", item_id="uncertain", paused=1)
    order(engine, market, "overlimit", item_id="expensive")
    order(engine, market, "unknown", item_id="uncertain")
    db.execute("UPDATE orders SET cost=200 WHERE id='overlimit'")
    db.execute("UPDATE orders SET stage='review' WHERE id='unknown'")
    db.set("automatic_delivery_v068", False)
    db.set("paused", True)
    Engine(db, market, engine.kosell)
    assert not db.one("SELECT paused FROM bindings WHERE item_id='manual'")["paused"]
    assert db.one("SELECT paused FROM bindings WHERE item_id='expensive'")["paused"]
    assert db.one("SELECT paused FROM bindings WHERE item_id='uncertain'")["paused"]
    assert db.get("paused") is True


async def test_cards_have_no_individual_delivery_or_provider_launch_switch(panel):
    ui, session, send = panel
    deal, _, pid = snapshot_shop(ui.engine, ui.engine.market)
    await send(callback="lot:" + ORIGINAL)
    assert "lotflag:paused" not in str(session.calls[-1].reply_markup)
    await send(callback="lotflag:paused:" + ORIGINAL)
    assert not ui.db.one("SELECT paused FROM bindings")["paused"]
    ui.db.execute("UPDATE providers SET enabled=0,checked_revision=0,checked_at=0")
    await send(callback=f"x:check:{pid}")
    assert ui.engine.external.enabled(ui.engine.external.provider(pid))
    assert "x:toggle:" not in str(session.calls[-1].reply_markup)
    assert not ui.db.all("SELECT * FROM provider_orders")


@pytest.mark.parametrize("case", ["fresh", "old", "several", "latest_not_link"])
async def test_link_received_before_snapshot_resolution_is_reused_only_when_unambiguous(app, case):
    engine, db, market, _ = app
    deal, supplier, _ = snapshot_shop(engine, market)
    conversation = Conversations(engine)
    await conversation.handle(
        Message(
            "link",
            deal.chat_id,
            deal.buyer_id,
            "https://t.me/channel_test",
            now() - 700 if case == "old" else now(),
        )
    )
    if case == "latest_not_link":
        await conversation.handle(Message("new", deal.chat_id, deal.buyer_id, "Изменю ссылку", now() + 1))
    if case == "several":
        order(engine, market, "another", item_id="another-item")
    await engine.poll_orders()
    row = db.one("SELECT * FROM provider_orders WHERE order_id=?", (deal.id,))
    assert row["state"] == ("draft" if case == "fresh" else "waiting_input")
    assert not supplier.creates


@pytest.mark.parametrize("mode", ["stock", "kosell"])
async def test_snapshot_uses_original_stock_or_rental_configuration(app, mode):
    engine, db, market, kosell = app
    deal, _, _ = snapshot_shop(engine, market)
    db.execute("UPDATE bindings SET module=?,fulfillment='',product_id=7,hours=1", (mode,))
    db.add_stock(ORIGINAL, ["account-secret", "spare-secret"])
    await engine.poll_orders()
    await engine.flush(telegram)
    await engine.poll_orders()
    assert engine.order(deal.id)["stage"] == "delivered"
    assert engine.order(deal.id)["item_id"] == ORIGINAL
    assert len(kosell.rents) == (1 if mode == "kosell" else 0)
    if mode == "stock":
        assert db.one("SELECT count(*) n FROM stock WHERE state='free'")["n"] == 1


def test_price_hold_releases_after_limits_are_corrected_without_delivery_switch(app):
    engine, db, market, _ = app
    binding(db, paused=1, max_cost=100)
    order(engine, market)
    db.execute("UPDATE orders SET cost=200")
    db.set("delivery_hold:item1", "limits")
    engine.refresh_delivery_hold("item1")
    assert db.one("SELECT paused FROM bindings")["paused"]
    db.execute("UPDATE bindings SET max_cost=300")
    engine.refresh_delivery_hold("item1")
    assert not db.one("SELECT paused FROM bindings")["paused"]


async def test_native_currency_hold_requires_native_limit_change(app):
    engine, db, market, _ = app
    deal, _, _ = snapshot_shop(engine, market)
    await engine.poll_orders()
    db.execute("UPDATE external_bindings SET max_native='3'")
    db.execute("UPDATE provider_orders SET native_amount='5',currency='RUB',cost_rub=500")
    db.execute("UPDATE bindings SET paused=1")
    db.set("delivery_hold:" + ORIGINAL, "limits")
    engine.refresh_delivery_hold(ORIGINAL)
    assert db.one("SELECT paused FROM bindings")["paused"]
    db.execute("UPDATE external_bindings SET max_native='6'")
    engine.refresh_delivery_hold(ORIGINAL)
    assert not db.one("SELECT paused FROM bindings")["paused"]


async def test_playerok_adapter_passes_complete_snapshot_identity(app):
    engine, _, market, _ = app
    deal, _, _ = snapshot_shop(engine, market)
    item = {**market.items[ORIGINAL], "id": SNAPSHOT}
    data = {
        "id": deal.id,
        "item": item,
        "user": {"id": deal.buyer_id},
        "chat": {"id": deal.chat_id},
        "status": "PAID",
        "createdAt": utc(deal.created_at),
    }
    api = Playerok(
        {"cookie": "token=fake", "user_agent": "test"},
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": {"deal": data}})),
    )
    api.user_id = "seller"
    try:
        parsed = await api.deal(deal.id)
        assert parsed.item_id == SNAPSHOT
        assert parsed.item_identity["game"] == "telegram"
        assert parsed.item_identity["category"] == "social"
        assert parsed.item_identity["seller"] == "seller"
        assert parsed.item_identity["attachments"] == ["cover"]
        assert parsed.item_identity["description"] == item["description"]
    finally:
        await api.close()
