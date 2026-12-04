"""Regression cases for order, recovery, and reporting failures found in v0.7.2."""

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from conftest import binding, order, telegram
from openpyxl import load_workbook
from test_external import configure, prepare
from test_setup_console import TOKEN, FakeConsole

from shopbot.analytics import Analytics
from shopbot.cli import _verify_visibility
from shopbot.conversations import Conversations
from shopbot.external import encoded
from shopbot.listings import Listings
from shopbot.live_cards import LiveCards
from shopbot.models import Message, ServiceError, now
from shopbot.providers import ProviderClient
from shopbot.rentals import Rentals
from shopbot.runtime import Runtime
from shopbot.setup_console import configure as configure_console
from shopbot.updates import Updates


@pytest.mark.parametrize("condition", ["refund", "pause"])
async def test_kosell_checks_order_again_after_quote(app, monkeypatch, condition):
    engine, db, market, kosell = app
    binding(db)
    deal = order(engine, market)

    async def balance():
        if condition == "refund":
            market.deals[deal.id] = replace(deal, status="ROLLED_BACK")
        else:
            db.set("paused", True)
        return {"balance_rub": 100}

    monkeypatch.setattr(kosell, "balance", balance)
    await engine.process(deal.id)
    assert not kosell.rents
    assert engine.order(deal.id)["stage"] == ("cancelled" if condition == "refund" else "rent_pending")


@pytest.mark.parametrize("recipient,creates", [("Hello", 0), ("@hello", 1), ("https://t.me/hello", 1)])
async def test_plain_stars_greeting_requires_confirmation(app, recipient, creates):
    engine, db, market, _ = app
    supplier, provider_id = configure(engine)
    db.execute(
        "UPDATE providers SET settings=? WHERE id=?",
        (encoded({"confirm": False, "rates": {"TON": {"value": "250", "at": now()}}}), provider_id),
    )
    deal = order(engine, market, price=100_000)
    await engine.process(deal.id)
    await Conversations(engine).handle(Message("recipient", deal.chat_id, deal.buyer_id, recipient, now()))
    await engine.process(deal.id)
    assert len(supplier.creates) == creates
    assert db.one("SELECT state FROM provider_orders")["state"] == ("processing" if creates else "draft")


async def test_paused_playerok_and_old_admin_do_not_block_current_telegram(app):
    engine, db, market, _ = app
    deal = order(engine, market)
    db.set("paused", True)
    for count in range(40):
        db.enqueue("playerok", "chat", "queued", "buyer:" + str(count))
    db.set("admins", [1])
    db.notify("old admin", "previous")
    db.set("admins", [2])
    db.notify("current admin", "current")
    send = AsyncMock(return_value="id")
    await engine.flush(send)
    send.assert_awaited_once_with("2", "current admin", None, "message")
    assert not market.sends
    bot = SimpleNamespace(edit_message_text=AsyncMock(), send_message=AsyncMock())
    db.execute("INSERT INTO live_order_cards VALUES (?,?,?,?,?)", ("1", deal.id, 100, "old", 0))
    await LiveCards(SimpleNamespace(db=db, bot=bot)).refresh()
    assert not db.all("SELECT * FROM live_order_cards")
    bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_not_awaited()


async def test_bad_deal_does_not_block_good_order(app, monkeypatch):
    engine, db, market, _ = app
    binding(db, "stock")
    bad = order(engine, market, order_id="bad")
    good = order(engine, market, order_id="good")
    db.add_stock("item1", ["test entry"])
    read = market.deal

    async def deal(oid):
        if oid == bad.id:
            raise ServiceError("playerok_missing_buyer_or_chat")
        return await read(oid)

    monkeypatch.setattr(market, "deal", deal)
    await engine.poll_orders()
    await engine.flush(telegram)
    assert engine.order(good.id)["stage"] == "delivered"
    assert engine.order(bad.id)["stage"] == "new"


async def test_return_cancels_pending_guard_and_releases_unexposed_stock(app):
    engine, db, market, _ = app
    binding(db)
    rental = order(engine, market)
    await engine.process(rental.id)
    await engine.flush(telegram)
    await Conversations(engine).handle(
        Message("request", rental.chat_id, rental.buyer_id, "!код RNT-1", now())
    )
    market.deals[rental.id] = replace(rental, status="ROLLED_BACK")
    await engine.flush(telegram)
    assert db.one("SELECT state FROM outbox WHERE purpose='guard'")["state"] == "cancelled"
    assert market.sends == 1

    binding(db, "stock", item_id="stock")
    stock = order(engine, market, order_id="stock-order", item_id="stock")
    db.add_stock("stock", ["test entry"])
    await engine.process(stock.id)
    engine.accept(replace(stock, status="ROLLED_BACK"))
    assert db.one("SELECT state,order_id FROM stock") == {"state": "free", "order_id": None}
    assert db.one("SELECT state FROM outbox WHERE order_id=?", (stock.id,))["state"] == "cancelled"


async def test_short_provider_cooldown_does_not_discard_recipient(app):
    engine, db, market, _ = app
    supplier, provider_id = configure(engine, "vingboost")
    deal, _ = await prepare(engine, market, destination="https://t.me/sample")
    db.execute("UPDATE provider_orders SET state='ready'")
    db.set("provider_retry:" + str(provider_id), now() + 10)
    await engine.process(deal.id)
    assert db.one("SELECT state FROM provider_orders")["state"] == "ready"
    assert not supplier.creates
    db.set("provider_retry:" + str(provider_id), 0)
    db.set("retry:" + deal.id, 0)
    await engine.process(deal.id)
    assert len(supplier.creates) == 1


async def test_order_resumes_when_exchange_rate_is_available(app):
    engine, db, market, _ = app
    configure(engine)
    db.set("automatic_purchase_limits", True)
    db.execute("UPDATE providers SET settings='{}'")
    deal = order(engine, market, price=100_000)
    await engine.process(deal.id)
    assert engine.order(deal.id)["stage"] == "new"
    assert db.get("retry:" + deal.id) > now()
    db.set("fx:TON", {"value": "250", "expires": now() + 60})
    db.set("retry:" + deal.id, 0)
    await engine.process(deal.id)
    assert db.one("SELECT state FROM provider_orders")["state"] == "waiting_input"


async def test_nonambiguous_refund_rate_limit_retries_on_next_cycle(app, monkeypatch):
    engine, db, market, _ = app
    _, pid = configure(engine, "vingboost")
    db.execute("UPDATE providers SET settings=? WHERE id=?", (encoded({"auto_refund": True}), pid))
    deal = order(engine, market)
    await engine.process(deal.id)
    db.execute("UPDATE provider_orders SET state='rejected',cost_rub=0")
    refund = AsyncMock(side_effect=ServiceError("playerok_rate_limit", retry_after=10))
    monkeypatch.setattr(market, "refund", refund)
    await engine.external.refund(deal.id)
    assert db.get("refund_pending:" + deal.id) is False
    assert db.one("SELECT next_poll FROM provider_orders")["next_poll"] > now()
    db.execute("UPDATE provider_orders SET next_poll=0")
    refund.side_effect = lambda _: market.deals.update({deal.id: replace(deal, status="ROLLED_BACK")})
    await engine.external.tick()
    assert refund.await_count == 2
    assert engine.order(deal.id)["market_status"] == "ROLLED_BACK"


async def test_rentals_expire_without_sending_credentials(app):
    engine, db, market, _ = app
    binding(db)
    k = order(engine, market)
    await engine.process(k.id)
    db.execute("UPDATE orders SET expires_at=1 WHERE id=?", (k.id,))
    await engine.flush(telegram)
    assert not market.sends and engine.order(k.id)["stage"] == "review"

    binding(db, "stock", item_id="own", fulfillment="own_rent")
    own = order(engine, market, order_id="own", item_id="own")
    Rentals(engine).add("own", ["test entry"])
    await engine.process(own.id)
    db.execute("UPDATE own_accounts SET expires_at=1")
    Rentals(engine).tick()
    assert engine.order(own.id)["stage"] == "review"


async def test_promotion_does_not_depend_on_auto_hide_and_missing_lot_is_isolated(app, monkeypatch):
    engine, db, market, _ = app
    binding(db, "stock", item_id="missing")
    configure(engine, "vingboost")
    db.execute("UPDATE bindings SET auto_bump=1,auto_restore=1 WHERE item_id='item1'")
    read = market.item

    async def item(i):
        return None if i == "missing" else await read(i)

    monkeypatch.setattr(market, "item", item)
    await Listings(engine).tick()
    assert market.actions == [("item1", "tier", "bump")]
    market.items["item1"]["status"] = "SOLD"
    db.execute("UPDATE bindings SET last_listing_action=0")
    await Listings(engine).tick()
    assert market.actions[-1] == ("item1", "tier", "publish")
    assert not market.transitions


async def test_mark_sent_retries_known_rate_limit(app, monkeypatch):
    engine, db, market, _ = app
    binding(db, "stock")
    deal = order(engine, market)
    engine.update(deal.id, stage="delivered")
    db.set("manual_mark:" + deal.id, True)
    engine.schedule(deal.id, "mark_sent", now())
    mark = AsyncMock(side_effect=[ServiceError("playerok_rate_limit", retry_after=10), None])
    monkeypatch.setattr(market, "mark_sent", mark)
    await engine.run_jobs()
    assert db.one("SELECT state FROM jobs")["state"] == "pending"
    db.execute("UPDATE jobs SET due_at=0")
    await engine.run_jobs()
    assert db.one("SELECT state FROM jobs")["state"] == "done"
    assert mark.await_count == 2


async def test_console_visibility_preserves_intent_if_restore_read_fails(app, monkeypatch):
    _, db, market, _ = app
    original = await market.item("test-lot")
    monkeypatch.setattr("shopbot.cli.Database", lambda *args: db)
    monkeypatch.setattr("shopbot.cli.market_from_config", lambda *args: market)
    monkeypatch.setattr(db, "close", Mock())
    monkeypatch.setattr(market, "close", AsyncMock(), raising=False)
    monkeypatch.setattr(market, "item", AsyncMock(side_effect=[original, original, ServiceError("network")]))
    with pytest.raises(ServiceError):
        await _verify_visibility(SimpleNamespace(data_dir=db.path.parent, encryption_key="test"), "test-lot")
    assert market.items["test-lot"]["status"] == "PAUSED"
    assert db.get("visibility_test_pending")["phase"] == "hide_verified"
    db.conn.close()


def test_daily_reports_are_contiguous_across_restart(app, tmp_path, monkeypatch):
    engine, db, _, _ = app
    config = SimpleNamespace(data_dir=tmp_path, admins=[])
    db.set("daily_report", True)
    db.set("report_time", "09:00")
    fake_clock = Mock()
    monkeypatch.setattr("shopbot.runtime.datetime", fake_clock)
    ranges = []
    for day, hour in [(4, 9), (6, 8), (6, 9)]:
        runtime = Runtime(config, db, engine, None)
        fake_clock.now.return_value = datetime(2026, 12, day, hour, 1, tzinfo=engine.tz)
        export = Mock(side_effect=lambda path, **_: path)
        runtime.analytics.export = export
        runtime.maintenance()
        ranges.append(export.call_args.kwargs)
    assert ranges[0]["end"] == ranges[1]["start"]
    assert ranges[1]["end"] == ranges[2]["start"]


async def test_reviews_continue_when_one_order_is_unavailable(app, monkeypatch, tmp_path):
    engine, db, market, _ = app
    good = order(engine, market)
    db.set("reviews_pending", {"ids": ["missing", good.id]})
    monkeypatch.setattr(
        engine,
        "fetch_deal",
        AsyncMock(side_effect=[ServiceError("playerok_not_seller"), replace(good, rating=5)]),
    )
    runtime = Runtime(SimpleNamespace(data_dir=tmp_path), db, engine, None)
    await runtime.reviews_cycle()
    assert engine.order(good.id)["rating"] == 5
    assert db.get("reviews_pending")["ids"] == ["missing"]


def test_installer_preserves_current_configuration_when_token_check_fails(tmp_path):
    old = FakeConsole([TOKEN, "42"])
    configure_console(tmp_path, old)
    original = (tmp_path / ".env").read_text()
    verify = Mock(side_effect=ServiceError("telegram_connection_check_failed"))
    with pytest.raises(ServiceError):
        configure_console(tmp_path, FakeConsole(["9:" + "a" * 25, "55"]), verify_token=verify)
    assert (tmp_path / ".env").read_text() == original


async def test_split_search_has_bounded_continuation_after_first_thousand():
    offsets = []
    target = {
        "id": "target",
        "data": {"type": "stars", "quantity": 100, "username": "sample"},
        "payment": {
            "status": "completed",
            "completed_at": "2026-12-04T00:00:00Z",
            "amount": "1",
            "currency": "TON",
        },
    }

    def response(request):
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        invoices = [target] if offset == 1000 else [{"id": str(i)} for i in range(offset, offset + 100)]
        return httpx.Response(200, json={"ok": True, "message": {"items": invoices}})

    client = ProviderClient("split", "fixture", transport=httpx.MockTransport(response))
    snapshot = {"quantity": 100, "destination": "sample"}
    try:
        continuation = await client.status("target", snapshot)
        assert continuation == {"invoice_offset": 1000}
        assert len(offsets) == 10
        result = await client.status("target", snapshot, **continuation)
    finally:
        await client.close()
    assert result["state"] == "completed" and offsets[-1] == 1000


def test_expenses_match_summary_for_lot_without_sales(app, tmp_path):
    _, db, _, _ = app
    binding(db, "stock")
    db.execute(
        "INSERT INTO expenses VALUES (?,?,?,?,?,?,?,?)",
        ("promotion", None, "item1", "bump", 4000, "paid", "2026-12-04", now()),
    )
    workbook = load_workbook(Analytics(db).export(tmp_path / "report.xlsx", module="stock"))
    assert dict(workbook["Сводка"].values)["promotion"] == 4000
    assert sum(row[3] for row in list(workbook["Расходы"].values)[1:]) == 4000


def test_update_result_is_retried_after_interruption(app, tmp_path, monkeypatch):
    _, db, _, _ = app
    db.set("admins", [42])
    result = {"nonce": "a" * 32, "tag": "v1.0.0", "status": "success"}
    monkeypatch.setattr("shopbot.updates.read_json", lambda *args: result)
    with monkeypatch.context() as context:
        context.setattr(db, "notify", Mock(side_effect=RuntimeError("test interruption")))
        with pytest.raises(RuntimeError):
            Updates(db, tmp_path).consume_result()
    assert db.get("update_result_seen") is None
    Updates(db, tmp_path).consume_result()
    Updates(db, tmp_path).consume_result()
    assert len(db.all("SELECT * FROM outbox")) == 1


async def test_chat_retention_wipes_sent_payload_but_keeps_uncertain_and_dedup(app, tmp_path):
    engine, db, _, _ = app
    db.enqueue("playerok", "chat", "old reply", "sent", purpose="manual_reply")
    db.enqueue("playerok", "chat", "unconfirmed reply", "uncertain", purpose="manual_reply")
    db.execute("UPDATE outbox SET state=dedup,created_at=?", (now() - 31 * 86400,))
    runtime = Runtime(SimpleNamespace(data_dir=tmp_path, admins=[]), db, engine, None)
    await runtime.local_cycle()
    sent = db.one("SELECT * FROM outbox WHERE dedup='sent'")
    uncertain = db.one("SELECT * FROM outbox WHERE dedup='uncertain'")
    assert sent["ciphertext"] == "" and sent["state"] == "sent"
    assert db.decrypt(uncertain["ciphertext"]) == "unconfirmed reply"
    db.enqueue("playerok", "chat", "old reply", "sent", purpose="manual_reply")
    assert len(db.all("SELECT id FROM outbox")) == 2
