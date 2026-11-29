import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from conftest import binding, order, telegram
from test_external import configure, confirm, prepare
from test_telegram_ui import panel as panel

from shopbot.conversations import Conversations
from shopbot.maintenance import workflow_diagnostics
from shopbot.models import Message, ServiceError, now, utc
from shopbot.playerok import Playerok
from shopbot.presentation import Cards
from shopbot.ui_routes import view_route


async def test_marker_without_event_field_is_parsed_with_deal_id():
    data = {
        "id": "message",
        "user": {"id": "buyer"},
        "createdAt": utc(now()),
        "event": None,
        "text": "{{DEAL_CONFIRMED}}",
        "deal": {"id": "order"},
    }
    api = Playerok(
        {"cookie": "token=fake", "user_agent": "test"},
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "data": {
                        "chatMessages": {
                            "edges": [{"node": data}],
                            "pageInfo": {"hasNextPage": False},
                        }
                    }
                },
            )
        ),
    )
    try:
        (message,) = await api.messages("chat")
        assert message.system and message.event == "DEAL_CONFIRMED" and message.deal_id == "order"
    finally:
        await api.close()


async def test_deal_adapter_reads_review_text_and_preserves_seller_ownership():
    data = {
        "id": "order",
        "item": {"id": "item", "user": {"id": "seller"}, "price": 129, "name": "SMM"},
        "user": {"id": "buyer"},
        "chat": {"id": "chat"},
        "status": "CONFIRMED",
        "createdAt": utc(now()),
        "testimonial": {"rating": 5, "text": "Спасибо!"},
    }
    api = Playerok(
        {"cookie": "token=fake", "user_agent": "test"},
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"data": {"deal": data}})),
    )
    api.user_id = "seller"
    try:
        deal = await api.deal("order")
        assert deal.review_text == "Спасибо!" and deal.rating == 5 and deal.item_id == "item"
        api.user_id = "another-seller"
        with pytest.raises(ServiceError, match="playerok_not_seller"):
            await api.deal("order")
    finally:
        await api.close()


async def test_confirmation_and_review_are_authoritative_unique_and_encrypted(app):
    engine, db, market, kosell = app
    db.set("admins", [42])
    deal = order(engine, market, status="SENT")
    db.execute("UPDATE orders SET stage='ignored'")
    conversation = Conversations(engine)
    confirmed = replace(deal, status="CONFIRMED", completed_at=now())
    market.deals[deal.id] = confirmed
    message = Message("confirm", deal.chat_id, deal.buyer_id, "{{DEAL_CONFIRMED}}", now(), deal_id=deal.id)
    await conversation.handle(message)
    await conversation.handle(message)
    engine.accept(confirmed)
    assert len(db.all("SELECT * FROM outbox WHERE purpose='card:order:confirmed'")) == 1
    assert not db.all("SELECT * FROM outbox WHERE channel='playerok'")
    assert not db.all("SELECT * FROM outbox WHERE purpose='card:message'")
    cached = db.one("SELECT * FROM chat_messages WHERE id='confirm'")
    assert not cached["needs_reply"] and "{{" not in db.decrypt(cached["ciphertext"])
    card = Cards(engine).order(deal.id, "confirmed")
    assert "Подтверждение сделки" in card.text and "пока нет" in card.text
    assert 'href="https://playerok.com/deal/order1"' in card.text
    assert not any("refund" in str(b.callback_data) for row in card.keyboard.inline_keyboard for b in row)
    reviewed = replace(confirmed, rating=5, review_text="Приватный отзыв <b>отлично</b>")
    engine.accept(reviewed)
    cipher = db.get("order_review:" + deal.id)
    engine.accept(reviewed)
    assert db.get("order_review:" + deal.id) == cipher
    assert len(db.all("SELECT * FROM outbox WHERE purpose='card:order:review'")) == 1
    text = Cards(engine).order(deal.id, "review").text
    assert "5 ⭐" in text and "&lt;b&gt;отлично&lt;/b&gt;" in text
    assert "Приватный отзыв".encode() not in db.path.read_bytes()
    engine.accept(replace(reviewed, review_text="Исправленный отзыв"))
    assert len(db.all("SELECT * FROM outbox WHERE purpose='card:order:review'")) == 2
    assert not kosell.rents and not market.sends


@pytest.mark.parametrize("case", ["paid", "wrong_chat", "ambiguous_chat", "old", "unknown_marker"])
async def test_marker_cannot_assert_financial_status_or_trigger_buyer_replies(app, case):
    engine, db, market, _ = app
    db.set("admins", [42])
    db.set("features", {"greeting": True, "ignore": True})
    deal = order(engine, market)
    engine.schedule(deal.id, "confirm_reminder", now() + 300)
    if case == "wrong_chat":
        market.deals[deal.id] = replace(deal, status="CONFIRMED", chat_id="another-chat")
    if case == "ambiguous_chat":
        order(engine, market, "second")
    await Conversations(engine).handle(
        Message(
            "event",
            deal.chat_id,
            deal.buyer_id,
            "{{UNKNOWN_EVENT}}" if case == "unknown_marker" else "{{DEAL_CONFIRMED}}",
            now() - 86400 if case == "old" else now(),
            deal_id="" if case == "ambiguous_chat" else deal.id,
        )
    )
    assert engine.order(deal.id)["market_status"] == "PAID"
    assert not db.all("SELECT * FROM outbox WHERE channel='playerok'")
    assert not db.all("SELECT * FROM outbox WHERE purpose='card:order:confirmed'")
    assert db.one("SELECT state FROM jobs")["state"] == "pending"
    assert not db.one("SELECT needs_reply FROM chat_messages")["needs_reply"]
    assert db.one("SELECT last_buyer_at FROM chats")["last_buyer_at"] == 0


async def test_smm_configured_before_purchase_uses_exact_binding_and_creates_once(app):
    engine, db, market, _ = app
    supplier, _ = configure(engine, "vingboost")
    deal, token = await prepare(engine, market, destination="https://t.me/channel_test")
    assert engine.order(deal.id)["module"] == "smm"
    await confirm(engine, deal, token)
    await asyncio.gather(engine.process(deal.id), engine.process(deal.id))
    assert len(supplier.creates) == 1
    assert db.one("SELECT state FROM provider_orders")["state"] == "processing"


async def test_ignored_paid_order_recovers_exact_binding_and_fulfils_once(app):
    engine, db, market, kosell = app
    db.set("admins", [42])
    deal = order(engine, market)
    assert engine.order(deal.id)["stage"] == "ignored"
    assert db.one("SELECT purpose FROM outbox")["purpose"] == "card:order:new"
    binding(db)
    engine.accept(deal)
    assert engine.order(deal.id)["stage"] == "new" and engine.order(deal.id)["module"] == "kosell"
    await asyncio.gather(engine.process(deal.id), engine.process(deal.id))
    await engine.flush(telegram)
    engine.accept(deal)
    await engine.process(deal.id)
    assert len(kosell.rents) == 1 and market.sends == 1


async def test_poll_automatically_recovers_ignored_paid_smm_with_same_item_id(app):
    engine, db, market, _ = app
    deal = order(engine, market)
    supplier, _ = configure(engine, "vingboost")
    await engine.poll_orders()
    assert engine.order(deal.id)["module"] == "smm"
    assert engine.order(deal.id)["stage"] == "external_wait"
    assert db.one("SELECT state FROM provider_orders")["state"] == "waiting_input"
    assert not supplier.creates


async def test_marker_refreshes_exact_order_when_chat_has_multiple_orders(app):
    engine, db, market, _ = app
    db.set("admins", [42])
    first = order(engine, market, "first", status="SENT")
    second = order(engine, market, "second")
    market.deals[first.id] = replace(first, status="CONFIRMED")
    await Conversations(engine).handle(
        Message("event", first.chat_id, first.buyer_id, "{{DEAL_CONFIRMED}}", now(), deal_id=first.id)
    )
    assert engine.order(first.id)["market_status"] == "CONFIRMED"
    assert engine.order(second.id)["market_status"] == "PAID"
    assert db.one("SELECT order_id FROM outbox WHERE purpose='card:order:confirmed'")["order_id"] == first.id


@pytest.mark.parametrize(
    "case",
    [
        "SENT",
        "CONFIRMED",
        "CONFIRMED_AUTOMATICALLY",
        "ROLLED_BACK",
        "historical",
        "problem",
        "paused",
        "other_id",
        "cost",
        "rental_uid",
        "request_json",
        "delivered_at",
        "idem_key",
        "target_order_id",
        "outbox",
        "stock",
        "expense",
        "provider",
        "module",
    ],
)
def test_ignored_order_is_not_automatically_rebought_with_any_execution_footprint(app, case):
    engine, db, market, kosell = app
    deal = order(engine, market)
    binding(db, item_id="different" if case == "other_id" else "item1", paused=case == "paused")
    if case in {"SENT", "CONFIRMED", "CONFIRMED_AUTOMATICALLY", "ROLLED_BACK"}:
        deal = replace(deal, status=case)
    elif case == "problem":
        deal = replace(deal, problem=True)
    elif case == "historical":
        db.execute("UPDATE orders SET historical=1")
    elif case in {
        "cost",
        "rental_uid",
        "request_json",
        "delivered_at",
        "idem_key",
        "target_order_id",
        "module",
    }:
        db.execute(f"UPDATE orders SET {case}=?", (0 if case in {"cost", "delivered_at"} else "saved",))
    elif case == "outbox":
        db.enqueue("playerok", deal.chat_id, "saved", "saved", order_id=deal.id)
    elif case == "stock":
        db.add_stock("item1", ["credential"])
        db.reserve_stock(deal.id, "item1")
    elif case == "expense":
        db.execute(
            "INSERT INTO expenses VALUES ('expense',?,'item1','purchase',1,'reserved','2026-11-29',?)",
            (deal.id, now()),
        )
    elif case == "provider":
        _, pid = configure(engine, "vingboost", item_id="another")
        db.execute(
            "INSERT INTO provider_orders(order_id,provider_id,revision,snapshot,created_at,updated_at) VALUES (?,?,1,'{}',?,?)",
            (deal.id, pid, now(), now()),
        )
    engine.accept(deal)
    assert engine.order(deal.id)["stage"] in {"ignored", "cancelled"}
    assert not kosell.rents


def test_diagnostics_compare_order_item_binding_without_customer_data(app):
    engine, db, market, _ = app
    oid = "1f1ec233-93e9-6810-5060-3646313759b9"
    item = "1f1eb184-6305-60b0-a76e-5a8513c60e26"
    binding(db, item_id=item, fulfillment="smm")
    order(
        engine,
        market,
        oid,
        item_id=item,
        title="PRIVATE_TITLE",
        buyer_name="PRIVATE_BUYER",
        review_text="PRIVATE_REVIEW",
        rating=5,
    )
    rows = workflow_diagnostics(db)["orders"]
    assert rows[0]["order_id"] == oid and rows[0]["item_id"] == item
    assert rows[0]["binding_found"] and rows[0]["binding_mode"] == "smm"
    assert "PRIVATE" not in json.dumps(rows)
    db.execute("UPDATE bindings SET fulfillment='PRIVATE_SECRET'")
    assert workflow_diagnostics(db)["orders"][0]["binding_mode"] is None


async def test_ignored_order_binding_button_and_confirmed_actions(panel):
    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market, status="SENT")
    rid = ui.db.one("SELECT rowid rid FROM orders")["rid"]
    assert view_route(f"orderbinding:{rid}") == f"orderbinding:{rid}"
    await send(callback=f"orderbinding:{rid}")
    assert "не добавлен" in session.calls[-1].text
    binding(ui.db)
    await send(callback=f"orderbinding:{rid}")
    assert "сохранена настройка" in session.calls[-1].text
    await send(callback="ui:back")
    assert "Заказ" in session.calls[-1].text
    ui.engine.accept(replace(deal, status="CONFIRMED"))
    await send(callback="order:" + deal.id)
    actions = {b.callback_data for row in session.calls[-1].reply_markup.inline_keyboard for b in row}
    assert not any(a and a.startswith(("sent:", "refund:")) for a in actions)
    assert "Нет настроенной выдачи" not in session.calls[-1].text
