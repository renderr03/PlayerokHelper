from dataclasses import replace
from unittest.mock import AsyncMock

from conftest import binding, order
from test_external import configure
from test_telegram_ui import callbacks
from test_telegram_ui import panel as panel

from shopbot.listings import Listings
from shopbot.models import now


async def test_confirm_only_marks_paid_order_without_delivery(app, monkeypatch):
    engine, db, market, kosell = app
    binding(db, confirm_only=1)
    db.add_stock("item1", ["secret"])
    original = order(engine, market, status="PENDING")
    mark_sent = AsyncMock(wraps=market.mark_sent)
    monkeypatch.setattr(market, "mark_sent", mark_sent)
    monkeypatch.setattr(kosell, "products", AsyncMock(side_effect=AssertionError("supplier accessed")))
    monkeypatch.setattr(
        engine, "purchase_binding", AsyncMock(side_effect=AssertionError("supplier accessed"))
    )
    await Listings(engine).tick()
    assert not market.transitions

    await engine.process(original.id)
    await engine.run_jobs()
    mark_sent.assert_not_called()
    market.deals[original.id] = replace(original, status="PAID", problem=True)
    await engine.process(original.id)
    await engine.run_jobs()
    mark_sent.assert_not_called()

    market.deals[original.id] = replace(original, status="PAID")
    for _ in range(2):
        await engine.process(original.id)
        await engine.run_jobs()
    mark_sent.assert_awaited_once_with(original.id)
    row = engine.order(original.id)
    assert (row["module"], row["stage"], row["market_status"]) == ("confirm_only", "marked_sent", "SENT")
    assert row["delivered_at"] is None and row["cost"] is None
    assert db.one("SELECT state FROM stock")["state"] == "free"
    assert not db.one("SELECT id FROM outbox WHERE channel='playerok'")


async def test_removing_lot_cancels_queued_confirmation_and_keeps_legacy_data(panel):
    ui, session, send = panel
    engine, db, market = ui.engine, ui.db, ui.engine.market
    configure(engine)
    db.add_stock("item1", ["secret"])
    await send(callback="lot:item1")
    delivery = next(x for x in callbacks(session.calls[-1]) if x and x.startswith("product:delivery:"))
    await send(callback=delivery)
    await send(callback="lotmode:1:item1")
    enable = next(x for x in callbacks(session.calls[-1]) if x and x.startswith("lotchange_yes:"))
    await send(callback=enable)
    assert db.one("SELECT confirm_only FROM bindings")["confirm_only"] == 1
    assert db.one("SELECT provider_id FROM external_bindings") is not None
    deal = order(engine, market)
    await engine.process(deal.id)
    assert db.one("SELECT state FROM jobs")["state"] == "pending"
    await send(callback="lot:item1")
    details = next(x for x in callbacks(session.calls[-1]) if x and x.startswith("product:details:"))
    await send(callback=details)
    assert "lotremove:item1" in callbacks(session.calls[-1])
    await send(callback="lotremove:item1")
    confirm = next(x for x in callbacks(session.calls[-1]) if x and x.startswith("lotchange_yes:"))
    await send(callback=details)
    await send(callback=confirm)
    assert db.one("SELECT item_id FROM bindings")
    await send(callback=details)
    await send(callback="lotremove:item1")
    confirm = next(x for x in callbacks(session.calls[-1]) if x and x.startswith("lotchange_yes:"))
    await send(callback=confirm)
    await engine.run_jobs()
    assert db.one("SELECT item_id FROM bindings") is None
    assert db.one("SELECT item_id FROM external_bindings") is None
    assert db.one("SELECT id FROM providers") is not None
    assert db.one("SELECT state FROM stock")["state"] == "free"
    assert engine.order(deal.id)["stage"] == "ignored"
    assert market.deals[deal.id].status == "PAID"
    assert not market.transitions


async def test_confirm_only_can_be_selected_in_lot_wizard(panel):
    ui, session, send = panel
    lot_id = "02d57c00-d5bd-4f31-8a31-ab3b2fb2af13"
    await send(callback="bind:new")
    await send(lot_id)
    assert "s:bindtype:confirm_only" in callbacks(session.calls[-1])
    await send(callback="s:bindtype:confirm_only")
    await send("Индивидуальная услуга")
    save = next(x for x in callbacks(session.calls[-1]) if x and x.startswith("binding_save:"))
    await send(callback=save)
    row = ui.db.one("SELECT * FROM bindings WHERE item_id=?", (lot_id,))
    assert row["confirm_only"] == 1
    assert not row["product_id"]
    assert "Отметка выполнения после оплаты" in session.calls[-1].text


async def test_confirm_only_ambiguous_result_is_reconciled_without_repeat(app, monkeypatch):
    from shopbot.models import ServiceError

    engine, db, market, _ = app
    binding(db, module="stock", confirm_only=1)
    deal = order(engine, market)
    mark_sent = AsyncMock(side_effect=ServiceError("lost_response", ambiguous=True))
    monkeypatch.setattr(market, "mark_sent", mark_sent)
    await engine.process(deal.id)
    await engine.run_jobs()
    assert db.one("SELECT state FROM jobs")["state"] == "uncertain"
    await engine.process(deal.id)
    await engine.run_jobs()
    assert db.one("SELECT state FROM jobs")["state"] == "uncertain"
    market.deals[deal.id] = replace(deal, status="SENT")
    db.execute("UPDATE jobs SET due_at=?", (now(),))
    await engine.run_jobs()
    mark_sent.assert_awaited_once_with(deal.id)
    assert engine.order(deal.id)["stage"] == "marked_sent"
