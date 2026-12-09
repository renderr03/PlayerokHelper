import asyncio
from dataclasses import replace

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from conftest import binding, order, telegram
from test_external import configure, confirm
from test_telegram_ui import callbacks
from test_telegram_ui import panel as panel  # noqa: F401

from shopbot.kosell import KOSell
from shopbot.models import ServiceError, now
from shopbot.order_progress import record
from shopbot.runtime import Runtime
from shopbot.shop_tools import save_template


async def test_external_paid_order_uses_paid_price_even_when_listing_unavailable(app):
    engine, db, market, _ = app
    db.set("automatic_purchase_limits", True)
    db.set("fee_percent", 10)
    supplier, _ = configure(engine, "vingboost")
    deal = order(engine, market, price=40000)
    await engine.process(deal.id)
    # Remove/sell out the live listing on Playerok after the buyer paid.
    market.items.pop(deal.item_id, None)
    await engine.external.input(engine.order(deal.id), "https://t.me/channel_test")
    token = db.one("SELECT confirmation FROM provider_orders")["confirmation"]
    await confirm(engine, deal, token)
    await engine.process(deal.id)
    assert len(supplier.creates) == 1
    assert db.one("SELECT state FROM provider_orders")["state"] == "processing"


async def test_prepare_rent_does_not_overwrite_cancelled_order_on_refund(app):
    engine, db, market, kosell = app
    binding(db)
    deal = order(engine, market)

    async def slow_products():
        market.deals[deal.id] = replace(deal, status="ROLLED_BACK")
        engine.accept(market.deals[deal.id])
        return [{"id": 7, "available_accounts": 1, "min_hours": 1, "max_hours": 24}]

    kosell.products = slow_products
    await engine.process(deal.id)
    assert engine.order(deal.id)["stage"] == "cancelled"
    assert not kosell.rents


def test_stock_delivery_releases_reserved_stock_when_delivery_text_too_long(app):
    engine, db, market, _ = app
    binding(db, module="stock", instruction="x" * 2000)
    db.add_stock("item1", ["y" * 2000], 100)
    deal = order(engine, market)
    engine.stock_delivery(engine.order(deal.id), db.one("SELECT * FROM bindings"))
    assert engine.order(deal.id)["stage"] == "review"
    assert db.one("SELECT state,order_id FROM stock")["state"] == "free"
    assert db.one("SELECT order_id FROM stock")["order_id"] is None


async def test_kosell_extend_passes_idempotency_key_and_retries_429(app):
    engine, db, market, kosell = app
    binding(db, module="kosell")
    binding(db, module="extend", item_id="ext1")
    first = order(engine, market, "rent1")
    engine.update(first.id, stage="delivered", rental_uid="uid:1", expires_at=now() + 3600)
    ext = order(engine, market, "ext-order", item_id="ext1")
    engine.update(ext.id, target_order_id=first.id, stage="extension_ready")

    async def rate_limited(uid, hours, currency="RUB", *, key=None):
        assert key == "playerok:extend:" + ext.id
        raise ServiceError("kosell_rate_limit", retry_after=45)

    kosell.extend = rate_limited
    await engine.process(ext.id)
    assert engine.order(ext.id)["stage"] == "extension_ready"
    assert db.get("retry:" + ext.id, 0) > now()


async def test_kosell_client_extend_sends_idempotency_header():
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "success": True,
                "currency": "RUB",
                "price_paid": 5,
                "new_expires_at": "2026-12-10T12:00:00Z",
            },
        )

    client = KOSell("https://example.test", "secret", transport=httpx.MockTransport(handle))
    try:
        await client.extend("uid-1", 2, key="idem-extend-1")
        assert seen[0].headers["Idempotency-Key"] == "idem-extend-1"
    finally:
        await client.close()


async def test_failed_delivery_outbox_transitions_order_out_of_sending_and_uncertain_backs_off(app):
    engine, db, market, _ = app
    binding(db, module="stock")
    db.add_stock("item1", ["secret:line"], 100)
    deal = order(engine, market)
    await engine.process(deal.id)
    assert engine.order(deal.id)["stage"] == "sending"
    db.execute("UPDATE outbox SET state='failed',error='playerok_rejected' WHERE order_id=?", (deal.id,))
    await engine.flush_channel("playerok", telegram)
    assert engine.order(deal.id)["stage"] == "review"

    db.execute("UPDATE outbox SET state='uncertain' WHERE order_id=?", (deal.id,))
    calls = 0

    async def empty_messages(chat_id, since=None):
        nonlocal calls
        calls += 1
        return []

    market.messages = empty_messages
    await engine.flush_channel("playerok", telegram)
    await engine.flush_channel("playerok", telegram)
    assert calls == 1


def test_reentrant_database_transaction_uses_savepoints(app):
    _, db, _, _ = app
    with db.transaction():
        db.set("outer", "ok")
        with pytest.raises(RuntimeError):
            with db.transaction():
                db.set("inner", "should-rollback")
                raise RuntimeError("boom")
        assert db.get("outer") == "ok"
        assert db.get("inner") is None
    assert db.get("outer") == "ok"


async def test_runtime_scheduled_survives_db_failure_inside_error_handler(app, monkeypatch):
    engine, db, _, _ = app
    runtime = Runtime(None, db, engine, None)
    calls = 0

    async def flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ServiceError("playerok_network")
        raise asyncio.CancelledError()

    monkeypatch.setattr(db, "set", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("sqlite locked")))
    with pytest.raises(asyncio.CancelledError):
        await runtime.scheduled("orders", flaky, 0)
    assert calls == 2


async def test_smm_product_opened_from_my_products_returns_to_my_products(panel):
    ui, session, send = panel
    configure(ui.engine, "vingboost", item_id="smm1")
    await send("/start")
    await send(callback="bindings:all")
    await send(callback="lot:smm1")
    assert "bindings:all" in callbacks(session.calls[-1])
    await send(callback="product:delivery:1")
    await send(callback="lot:smm1")
    assert "bindings:all" in callbacks(session.calls[-1])
    await send(callback="bindings:all")
    assert "menu:home" in callbacks(session.calls[-1])


async def test_slash_command_opens_new_panel_below_newer_notifications(panel):
    ui, session, send = panel
    ui.db.set("admins", [42])
    await send("/start")
    old_id = ui.panels[(ui.bot.id, 42, 42)].message_id
    remote = await ui.send_admin("42", "Новое уведомление", purpose="message")
    await send("/status")
    result = session.calls[-1]
    new_id = ui.panels[(ui.bot.id, 42, 42)].message_id
    assert isinstance(result, SendMessage)
    assert new_id > int(remote) > old_id


async def test_status_and_attention_agree_on_paused_orders_count(panel):
    ui, session, send = panel
    binding(ui.db)
    deal1 = order(ui.engine, ui.engine.market, "o1")
    deal2 = order(ui.engine, ui.engine.market, "o2")
    ui.engine.update(deal1.id, stage="failed")
    ui.engine.update(deal2.id, stage="delivered")
    ui.db.execute("UPDATE orders SET problem=1 WHERE id=?", (deal2.id,))
    await send(callback="connect:status")
    assert "Приостановлено заказов: 2" in session.calls[-1].text
    await send(callback="menu:attention")
    assert "Приостановлено заказов: 2" in session.calls[-1].text


async def test_order_history_deduplicates_consecutive_identical_labels(panel):
    ui, session, send = panel
    configure(ui.engine, "vingboost")
    deal = order(ui.engine, ui.engine.market)
    ui.db.execute(
        "INSERT INTO provider_orders(order_id,provider_id,revision,state,snapshot,created_at,updated_at) "
        "VALUES (?,1,1,'completed','{}',1,1)",
        (deal.id,),
    )
    ui.engine.update(deal.id, stage="external_pending")
    record(ui.db, ui.engine.order(deal.id))
    ui.engine.update(deal.id, stage="delivered")
    record(ui.db, ui.engine.order(deal.id))
    rid = ui.db.one("SELECT rowid rid FROM orders WHERE id=?", (deal.id,))["rid"]
    await send(callback=f"orderhistory:{rid}")
    assert session.calls[-1].text.count("Поставщик выполнил заказ") == 1


async def test_template_detail_back_returns_to_templates_list(panel):
    ui, session, send = panel
    binding(ui.db)
    tid = save_template(ui.db, "item1", "Мой шаблон")
    await send(callback="v6:templates")
    await send(callback="v6:template:" + tid)
    assert "v6:templates" in callbacks(session.calls[-1])


async def test_stale_callback_query_answer_does_not_break_navigation(panel):
    ui, session, send = panel
    original = session.make_request

    async def fail_answer(bot, method, timeout=None):
        if method.__class__.__name__ == "AnswerCallbackQuery":
            raise TelegramBadRequest(method=method, message="Bad Request: query is too old")
        return await original(bot, method, timeout)

    session.make_request = fail_answer
    await send(callback="menu:auto")
    assert "Автонастройки" in session.calls[-1].text


async def test_exact_20_rows_pagination_omits_next_page_arrow(panel):
    ui, session, send = panel
    configure(ui.engine, "vingboost")
    for i in range(20):
        deal = order(ui.engine, ui.engine.market, order_id=f"ext-{i}")
        ui.engine.update(deal.id, module="smm")
        ui.db.execute(
            "INSERT INTO provider_orders(order_id,provider_id,revision,state,snapshot,created_at,updated_at) "
            "VALUES (?,1,1,'processing','{}',?,?)",
            (deal.id, i, i),
        )
    await send(callback="x:orders:smm:0")
    assert "x:orders:smm:1" not in callbacks(session.calls[-1])
    assert "→" not in str(session.calls[-1].reply_markup)


async def test_non_private_chat_messages_are_blocked_by_admin_middleware(panel):
    _, session, send = panel
    before = len(session.calls)
    await send("/status", chat_type="group")
    assert len(session.calls) == before
