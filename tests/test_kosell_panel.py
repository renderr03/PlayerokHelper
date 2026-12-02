"""Seller video: clean form input and a complete KOSell plugin entry point."""

import asyncio

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import DeleteMessage, EditMessageText, SendMessage
from conftest import binding
from test_telegram_ui import callbacks
from test_telegram_ui import panel as panel

ITEM = "d8037e8d-8858-44fa-83c0-372c85e0507b"


async def test_plugin_opens_kosell_tools_and_wallet_returns_to_plugin(panel):
    ui, session, send = panel
    await send("/start")
    anchor = ui.panels[(ui.bot.id, 42, 42)].message_id
    await send(callback="menu:plugins")
    assert "kosell:home" in callbacks(session.calls[-1])
    assert "v6:wallet" not in callbacks(session.calls[-1])
    await send(callback="kosell:home")
    assert {
        "kosell:lots",
        "kosell:new:kosell",
        "kosell:new:extend",
        "v6:wallet",
        "connect:key:kosell",
        "menu:plugins",
    } == callbacks(session.calls[-1])
    assert "Аренда KOSell" in session.calls[-1].text
    await send(callback="v6:wallet")
    assert "kosell:home" in callbacks(session.calls[-1])
    await send(callback="kosell:home")
    await send(callback="menu:plugins")
    assert isinstance(session.calls[-1], EditMessageText) and session.calls[-1].message_id == anchor
    assert sum(isinstance(c, SendMessage) for c in session.calls) == 1


async def test_kosell_catalog_includes_rent_and_extension_only_and_keeps_search_scope(panel):
    ui, session, send = panel
    binding(ui.db, item_id="rent", title="Игра · аренда", module="kosell")
    binding(ui.db, item_id="extend", title="Игра · продление", module="extend")
    binding(ui.db, item_id="stock", title="Склад", module="stock")
    binding(ui.db, item_id="own", title="Пул", module="stock", fulfillment="own_rent")
    await send(callback="kosell:home")
    assert "Настроено товаров: 2" in session.calls[-1].text
    await send(callback="kosell:lots")
    assert {"lot:rent", "lot:extend", "kosell:home", "kosell:new:kosell", "kosell:new:extend"} <= callbacks(
        session.calls[-1]
    )
    assert not {"lot:stock", "lot:own", "bind:new"} & callbacks(session.calls[-1])
    await send(callback="s:search")
    await send("продление")
    assert "lot:extend" in callbacks(session.calls[-1]) and "lot:rent" not in callbacks(session.calls[-1])
    await send(callback="lot:extend")
    assert "kosell:lots" in callbacks(session.calls[-1])
    await send(callback="kosell:lots")
    assert "Товары KOSell" in session.calls[-1].text


@pytest.mark.parametrize("mode", ["kosell", "extend"])
async def test_kosell_add_product_uses_selected_type_and_cleans_input(panel, mode):
    ui, session, send = panel

    async def items():
        yield {**await ui.engine.market.item(ITEM), "name": "Игра для аренды"}

    ui.engine.market.own_items = items
    await send("/start")
    anchor = ui.panels[(ui.bot.id, 42, 42)].message_id
    await send(callback="kosell:home")
    await send(callback="kosell:new:" + mode)
    await send(callback="v6:picklot:0")
    assert "v6:pickgame:0" in callbacks(session.calls[-1])
    assert (await send.fsm.get_data())["binding"]["module"] == mode
    await send(callback="v6:pickgame:0")
    await send(callback="v6:hours:24")
    inputs = [await send("Инструкция аренды")]
    row = ui.db.one("SELECT * FROM bindings WHERE item_id=?", (ITEM,))
    assert row["module"] == mode and row["product_id"] == 7
    assert row["hours"] == 24 and ui.db.get("auto_cost:" + ITEM)
    assert row["instruction"] == "Инструкция аренды"
    assert row["title"] == "Игра для аренды" and row["instruction"] == "Инструкция аренды"
    deleted = {c.message_id for c in session.calls if isinstance(c, DeleteMessage)}
    assert {m.message_id for m in inputs} <= deleted
    assert anchor not in deleted
    assert session.calls[-1].message_id == anchor
    assert "kosell:lots" in callbacks(session.calls[-1])
    assert not await send.fsm.get_state()
    assert not ui.engine.kosell.rents and not ui.engine.market.transitions


@pytest.mark.parametrize("button", ["ui:cancel", "ui:back"])
@pytest.mark.parametrize("restart", [False, True])
async def test_kosell_form_back_and_cancel_return_to_its_plugin(panel, button, restart):
    ui, session, send = panel
    await send(callback="kosell:home")
    await send(callback="kosell:new:kosell")
    anchor = ui.panels[(ui.bot.id, 42, 42)]
    if restart:
        await send.fsm.clear()
        ui.panels.clear()
    await send(callback=button, source=anchor)
    assert "kosell:new:kosell" in callbacks(session.calls[-1])
    assert "v6:wallet" in callbacks(session.calls[-1])
    assert not await send.fsm.get_state()


@pytest.mark.parametrize("button", ["kosell:home", "ui:cancel"])
async def test_kosell_key_form_returns_to_kosell_without_duplicate_secret_deletion(panel, button):
    _, session, send = panel
    await send(callback="kosell:home")
    await send(callback="connect:key:kosell")
    assert {"kosell:home", "ui:cancel"} == callbacks(session.calls[-1])
    await send(callback=button)
    assert "kosell:new:extend" in callbacks(session.calls[-1])


@pytest.mark.parametrize("failure", [None, "missing", "network", "timeout"])
async def test_form_input_cleanup_does_not_block_saving_and_keeps_notifications(panel, failure, monkeypatch):
    monkeypatch.setattr("shopbot.navigation.INPUT_DELETE_TIMEOUT", 0.01)
    ui, session, send = panel
    await send("/start")
    notification = await ui.send_admin("42", "Событие магазина", purpose="message")
    event_text = session.messages[int(notification)].text
    await send(callback="auto:messages")
    await send(callback="auto:event:greeting")
    await send(callback="text:greeting")
    before = len(session.calls)
    original = session.make_request

    async def request(bot, method, timeout=None):
        if isinstance(method, DeleteMessage) and failure:
            session.calls.append(method)
            if failure == "timeout":
                await asyncio.Event().wait()
            error = TelegramBadRequest if failure == "missing" else TelegramNetworkError
            raise error(method=method, message="delete failed")
        return await original(bot, method, timeout)

    session.make_request = request
    incoming = await send("Здравствуйте, {buyer}!")
    assert ui.db.get("templates")["greeting"] == "Здравствуйте, {buyer}!"
    deletes = [c for c in session.calls[before:] if isinstance(c, DeleteMessage)]
    assert len(deletes) == 1 and deletes[0].message_id == incoming.message_id
    assert session.messages[int(notification)].text == event_text
    assert not await send.fsm.get_state()
    assert "text:greeting" in callbacks(session.calls[-1])


async def test_invalid_form_input_is_cleaned_but_plain_messages_and_unauthorized_users_are_not(panel):
    _, session, send = panel
    await send("/start")
    await send(callback="bind:new")
    before = len(session.calls)
    invalid = await send("неверная ссылка")
    assert any(
        isinstance(c, DeleteMessage) and c.message_id == invalid.message_id for c in session.calls[before:]
    )
    await send(callback="ui:cancel")
    before = len(session.calls)
    await send("обычное сообщение")
    await send("/start", user=999)
    assert not any(isinstance(c, DeleteMessage) for c in session.calls[before:])
