from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from conftest import binding, order, telegram
from test_telegram_ui import panel as panel

from shopbot.models import ServiceError


def action(markup, prefix):
    return next(
        (
            b.callback_data
            for row in markup.inline_keyboard
            for b in row
            if (b.callback_data or "").startswith(prefix)
        ),
        None,
    )


async def test_unbound_order_can_be_confirmed_by_seller_from_notification(panel):
    ui, session, send = panel
    engine, market, db = ui.engine, ui.engine.market, ui.db
    deal = order(engine, market)
    assert engine.order(deal.id)["stage"] == "ignored"
    await send("/start")
    await send(callback="order:" + deal.id)
    assert action(session.calls[-1].reply_markup, "sent:") == "sent:" + deal.id

    event_id = await ui.send_admin("42", "", deal.id, "card:order:new")
    event = session.messages[int(event_id)]
    start = action(event.reply_markup, "card:sent:")
    assert start
    await send(callback=start, source=event)
    confirm = action(session.calls[-1].reply_markup, "sent_yes:")
    assert confirm and market.deals[deal.id].status == "PAID"
    # Newly attaching the lot must not start a purchase for an order already handled.
    binding(db)
    db.set("paused", True)
    await send(callback=confirm)
    assert market.deals[deal.id].status == "SENT"
    assert engine.order(deal.id)["stage"] == "ignored"
    assert "Ожидает подтверждения покупателя" in session.calls[-1].text
    assert not action(session.calls[-1].reply_markup, "sent:")
    assert not market.sends and not engine.kosell.rents
    await send(callback=confirm)
    assert market.deals[deal.id].status == "SENT"


@pytest.mark.parametrize("status,problem", [("ROLLED_BACK", False), ("PAID", True), ("SENT", False)])
async def test_delayed_mark_rechecks_fresh_order_before_mutation(panel, monkeypatch, status, problem):
    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market)
    await send("/start")
    await send(callback="sent:" + deal.id)
    confirm = action(session.calls[-1].reply_markup, "sent_yes:")
    assert confirm
    mark = AsyncMock()
    monkeypatch.setattr(ui.engine.market, "mark_sent", mark)
    ui.engine.market.deals[deal.id] = replace(deal, status=status, problem=problem)
    await send(callback=confirm)
    mark.assert_not_awaited()
    assert not action(session.calls[-1].reply_markup, "sent:")


async def test_navigation_invalidates_manual_confirmation(panel, monkeypatch):
    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market)
    mark = AsyncMock()
    monkeypatch.setattr(ui.engine.market, "mark_sent", mark)
    await send("/start")
    await send(callback="sent:" + deal.id)
    old = action(session.calls[-1].reply_markup, "sent_yes:")
    assert old
    await send(callback="menu:home")
    await send(callback=old)
    mark.assert_not_awaited()
    assert not ui.db.one("SELECT id FROM jobs WHERE kind='mark_sent'")


async def test_text_reply_sends_once_and_reports_success_even_on_pause(panel):
    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market)
    ui.db.set("paused", True)
    await send("/start")
    await send(callback="reply:" + deal.id)
    await send("Здравствуйте, подписка подключена.")
    send_action = action(session.calls[-1].reply_markup, "reply_send:")
    assert send_action
    await send(callback=send_action)
    assert "Ответ отправлен покупателю" in session.calls[-1].text
    await send(callback=send_action)
    await ui.engine.flush(telegram)
    assert ui.engine.market.sends == 1
    assert ui.engine.market.history[-1].text == "Здравствуйте, подписка подключена."


async def test_reply_without_connection_can_check_background_result(panel):
    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market)
    ui.db.set("live_enabled", False)
    await send("/start")
    await send(callback="reply:" + deal.id)
    await send("Ответ покупателю")
    await send(callback=action(session.calls[-1].reply_markup, "reply_send:"))
    assert "Нет связи с Playerok" in session.calls[-1].text
    check = action(session.calls[-1].reply_markup, "reply_status:")
    assert check and ui.engine.market.sends == 0
    ui.db.set("live_enabled", True)
    await ui.engine.flush(telegram)
    await send(callback=check)
    assert "Ответ отправлен покупателю" in session.calls[-1].text


async def test_reply_with_ambiguous_result_does_not_send_twice(panel):
    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market)
    ui.engine.market.lost_send = True
    await send("/start")
    await send(callback="reply:" + deal.id)
    await send("Заказ готов.")
    await send(callback=action(session.calls[-1].reply_markup, "reply_send:"))
    assert "не подтвердил отправку" in session.calls[-1].text
    check = action(session.calls[-1].reply_markup, "reply_status:")
    await ui.engine.flush(telegram)
    await send(callback=check)
    assert ui.engine.market.sends == 1 and "Ответ отправлен покупателю" in session.calls[-1].text


async def test_manual_mark_with_ambiguous_result_reconciles_without_replay(panel, monkeypatch):
    ui, session, send = panel
    deal = order(ui.engine, ui.engine.market)
    market = ui.engine.market

    async def lost_mark(oid):
        market.deals[oid] = replace(deal, status="SENT")
        raise ServiceError("network", ambiguous=True)

    mark = AsyncMock(side_effect=lost_mark)
    monkeypatch.setattr(market, "mark_sent", mark)
    await send("/start")
    await send(callback="sent:" + deal.id)
    await send(callback=action(session.calls[-1].reply_markup, "sent_yes:"))
    assert "сверяет результат" in session.calls[-1].text
    await ui.engine.run_jobs()
    assert ui.db.one("SELECT state FROM jobs WHERE kind='mark_sent'")["state"] == "done"
    assert ui.engine.order(deal.id)["market_status"] == "SENT"
    mark.assert_awaited_once_with(deal.id)
