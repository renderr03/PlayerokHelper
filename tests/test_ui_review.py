"""Local review regressions; API calls and Telegram are substituted."""

import json

import pytest
from aiogram.methods import EditMessageText, SendMessage
from conftest import binding, order
from test_external import configure
from test_telegram_ui import callbacks
from test_telegram_ui import panel as panel

from shopbot import __version__


@pytest.mark.parametrize("status", ["success", "failed", "rolled_back", "manual_required"])
async def test_update_result_has_next_action_without_install_button_even_if_new_release_exists(panel, status):
    ui, session, send = panel
    folder = ui.updates.folder
    folder.mkdir()
    (folder / "enabled.json").write_text('{"protocol":1}')
    (folder / "result.json").write_text(
        json.dumps({"nonce": "a" * 32, "tag": "v" + __version__, "status": status})
    )
    ui.db.set("admins", [42])
    ui.db.set("update_release", {"tag": "v9.0.0", "sha": "b" * 40, "body": "", "url": "https://example.test"})
    ui.updates.consume_result()
    ui.updates.consume_result()
    rows = ui.db.all("SELECT * FROM outbox WHERE purpose LIKE 'update_result:%'")
    assert len(rows) == 1 and rows[0]["purpose"] == "update_result:" + status
    remote = await ui.send_admin("42", ui.db.decrypt(rows[0]["ciphertext"]), purpose=rows[0]["purpose"])
    notice = session.calls[-1]
    labels = [b.text for row in notice.reply_markup.inline_keyboard for b in row]
    assert "menu:home" in callbacks(notice)
    assert not any("Обновить" in label or "Установить" in label for label in labels)
    if status == "success":
        assert callbacks(notice) - {None} == {"menu:home"}
        urls = [b.url for row in notice.reply_markup.inline_keyboard for b in row if b.url]
        assert urls == [f"https://github.com/renderr03/PlayerokHelper/releases/tag/v{__version__}"]
    else:
        assert "s:update-status" in callbacks(notice)
    await send(callback="menu:home", source=session.messages[int(remote)])
    assert "menu:plugins" in callbacks(session.calls[-1])


@pytest.mark.parametrize("available,busy", [(False, False), (True, False), (True, True)])
async def test_only_actionable_release_notice_offers_install(panel, available, busy):
    ui, session, _ = panel
    folder = ui.updates.folder
    folder.mkdir()
    (folder / "enabled.json").write_text('{"protocol":1}')
    if available:
        ui.db.set(
            "update_release", {"tag": "v9.0.0", "sha": "a" * 40, "body": "", "url": "https://example.test"}
        )
    if busy:
        (folder / "request.json").write_text("{}")
    await ui.send_admin("42", "Уведомление", purpose="update")
    labels = [b.text for row in session.calls[-1].reply_markup.inline_keyboard for b in row]
    assert ("⬆️ Обновить бота" in labels) == (available and not busy)
    assert "menu:home" in callbacks(session.calls[-1])


@pytest.mark.parametrize("mode,preset", [("stars", "split"), ("smm", "twiboost")])
async def test_external_catalog_returns_to_plugin_and_add_keeps_its_mode(panel, mode, preset):
    ui, session, send = panel
    configure(ui.engine, preset)
    await send("/start")
    anchor = ui.panels[(ui.bot.id, 42, 42)].message_id
    await send(callback="x:home:" + mode)
    await send(callback="x:catalog:" + mode)
    assert "x:home:" + mode in callbacks(session.calls[-1])
    assert "menu:plugins" not in callbacks(session.calls[-1])
    assert "x:new:" + mode in callbacks(session.calls[-1])
    await send(callback="x:new:" + mode)
    assert (await send.fsm.get_data())["binding_mode"] == mode
    await send(callback="ui:cancel")
    assert "x:catalog:" + mode in callbacks(session.calls[-1])
    assert isinstance(session.calls[-1], EditMessageText) and session.calls[-1].message_id == anchor
    assert sum(isinstance(c, SendMessage) for c in session.calls) == 1


@pytest.mark.parametrize("prefix", ["orders", "attention-orders"])
async def test_order_pagination_and_section_back_are_distinct(panel, prefix):
    ui, session, send = panel
    binding(ui.db)
    for index in range(12):
        deal = order(ui.engine, ui.engine.market, order_id="order" + str(index))
        ui.engine.update(deal.id, stage="review")
    await send(callback=prefix + ":1")
    result = session.calls[-1]
    assert prefix + ":0" in callbacks(result) and "menu:profile" in callbacks(result)
    assert sum(b.text.startswith("‹") for row in result.reply_markup.inline_keyboard for b in row) == 1
    await send(callback="menu:profile")
    assert "s:inbox:new:0" in callbacks(session.calls[-1])


async def test_wallet_currency_switch_keeps_both_balances_and_controls_without_refetch(panel):
    ui, session, send = panel
    calls = []

    async def balance():
        calls.append(True)
        return {"balance_rub": "100.00", "balance_usd": "12.3400"}

    ui.engine.kosell.balance = balance
    await send(callback="v6:wallet")
    anchor = ui.panels[(ui.bot.id, 42, 42)].message_id
    for currency in ["USD", "RUB"]:
        await send(callback="v6:pay:" + currency)
        result = session.calls[-1]
        assert "Кошельки KOSell" in result.text and "12.3400" in result.text and "100.00" in result.text
        assert {"v6:pay:USD", "v6:pay:RUB", "kosell:home"} == callbacks(result)
        assert result.message_id == anchor and ui.db.get("kosell_currency") == currency
    assert len(calls) == 1 and not ui.engine.kosell.rents


@pytest.mark.parametrize(
    "action,text,expected",
    [
        ("s:loyalty-threshold", "5", "s:loyalty-threshold"),
        ("s:bonus-instruction", "Подарок", "s:bonus-instruction"),
        ("s:quick:edit", "Приветствие | Здравствуйте!", "s:quick:edit"),
        ("s:margin:1", "50", "product:details:1"),
    ],
)
async def test_seller_setting_returns_to_its_card_instead_of_saved_dead_end(panel, action, text, expected):
    ui, session, send = panel
    binding(ui.db)
    await send(callback=action)
    await send(text)
    assert expected in callbacks(session.calls[-1])
    assert "Сохранено." not in session.calls[-1].text
    assert not await send.fsm.get_state()
