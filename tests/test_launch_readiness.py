"""Prelaunch UI coverage with substituted Telegram and supplier APIs."""

from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage
from conftest import binding
from test_external import configure, confirm, prepare
from test_telegram_ui import callbacks
from test_telegram_ui import panel as panel

from shopbot.models import ServiceError, now
from shopbot.playerok import Playerok

ITEM = "5e8ea253-e98d-44eb-8f0a-73d68dc6d6c7"


def actions(session):
    return callbacks(session.calls[-1]) - {None}


async def test_catalog_empty_browse_and_selection_have_only_relevant_controls(panel):
    ui, session, send = panel
    await send(callback="bindings:all")
    assert actions(session) == {"bind:new", "menu:home"}
    binding(ui.db, title="Игра")
    await send(callback="bindings:all")
    assert "s:selection" in actions(session)
    assert not {"s:bulk", "s:clear", "s:select:1", "s:select-page"} & actions(session)
    await send(callback="s:selection")
    assert {"s:select:1", "s:select-page", "s:browse"} <= actions(session)
    assert "s:bulk" not in actions(session)
    await send(callback="s:select:1")
    assert "s:bulk" in actions(session) and "s:clear" in actions(session)
    await send(callback="s:browse")
    assert not (await send.fsm.get_data())["selected_lots"]
    assert not {"s:bulk", "s:select:1"} & actions(session)


async def test_search_filters_and_changing_catalog_scope_do_not_leave_hidden_selections(panel):
    ui, session, send = panel
    binding(ui.db, item_id="stock", module="stock", title="Склад")
    binding(ui.db, item_id="kosell", title="Аренда")
    await send(callback="bindings:all")
    await send(callback="s:selection")
    await send(callback="s:select:1")
    await send(callback="kosell:lots")
    assert not (await send.fsm.get_data())["selected_lots"]
    assert "s:bulk" not in actions(session)
    await send(callback="s:filters")
    await send(callback="s:filter:paused")
    assert "ничего не найдено" in session.calls[-1].text
    assert "s:filter:all" in actions(session)
    await send(callback="s:filter:all")
    await send(callback="s:search")
    await send("такого товара нет")
    assert "s:search-clear" in actions(session)
    await send(callback="s:search-clear")
    assert "lot:kosell" in actions(session) and "lot:stock" not in actions(session)


@pytest.mark.parametrize("leave", ["s:browse", "s:clear", "kosell:lots", "menu:home"])
async def test_leaving_bulk_preview_invalidates_its_old_apply_button(panel, leave):
    ui, session, send = panel
    binding(ui.db, title="Аренда")
    await send(callback="bindings:all")
    await send(callback="s:selection")
    await send(callback="s:select-page")
    await send(callback="s:bulk-field:instruction")
    await send("Новая инструкция")
    confirm_action = next(a for a in actions(session) if a.startswith("s:apply:"))
    await send(callback=leave)
    await send(callback=confirm_action)
    assert "Предпросмотр устарел" in session.calls[-1].text
    assert not ui.db.one("SELECT paused FROM bindings")["paused"]


@pytest.mark.parametrize("mode", ["kosell", "extend", "stock", "own_rent", "own_extend", "stars", "smm"])
async def test_all_product_types_have_compact_cards_and_reachable_sections(panel, mode):
    ui, session, send = panel
    if mode in {"stars", "smm"}:
        configure(ui.engine, "split" if mode == "stars" else "twiboost", item_id=ITEM)
        ui.db.execute("UPDATE bindings SET title=? WHERE item_id=?", ("Мой товар", ITEM))
    else:
        binding(
            ui.db,
            item_id=ITEM,
            module="stock" if mode.startswith("own_") else mode,
            fulfillment=mode if mode.startswith("own_") else "",
            title="Мой товар",
        )
    rid = ui.db.one("SELECT rowid rid FROM bindings WHERE item_id=?", (ITEM,))["rid"]
    await send("/start")
    await send(callback="lot:" + ITEM)
    anchor = ui.panels[(ui.bot.id, 42, 42)].message_id
    root = session.calls[-1]
    assert ITEM not in root.text and "Мой товар" in root.text
    assert len(actions(session)) <= 8
    assert not any(
        a.startswith(("lotedit:", "x:lotedit:", "v6:price:", "v6:tplsave:")) for a in actions(session)
    )
    for section in ["delivery", "promotion", "details"]:
        await send(callback=f"product:{section}:{rid}")
        assert "lot:" + ITEM in actions(session)
        assert session.calls[-1].message_id == anchor
        if section == "delivery":
            assert any(a.startswith(("lotedit:", "x:lotedit:")) for a in actions(session))
        if section == "details":
            assert ITEM in session.calls[-1].text
        await send(callback="lot:" + ITEM)
    assert sum(isinstance(c, SendMessage) for c in session.calls) == 1
    assert not ui.engine.kosell.rents and not ui.engine.market.transitions


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("button", ["ui:cancel", "ui:back"])
async def test_product_field_cancel_returns_to_its_section_even_after_restart(panel, restart, button):
    ui, session, send = panel
    binding(ui.db, item_id=ITEM, title="Аренда")
    await send(callback="product:delivery:1")
    await send(callback="lotedit:hours:" + ITEM)
    anchor = ui.panels[(ui.bot.id, 42, 42)]
    if restart:
        ui.panels.clear()
        await send.fsm.clear()
    await send(callback=button, source=anchor)
    assert "lotedit:hours:" + ITEM in actions(session)
    assert session.calls[-1].message_id == anchor.message_id
    assert not await send.fsm.get_state()


async def test_saving_duration_and_toggling_promotion_keep_the_section(panel):
    ui, session, send = panel
    binding(ui.db, item_id=ITEM)
    await send(callback="product:delivery:1")
    await send(callback="lotedit:hours:" + ITEM)
    await send("48")
    assert ui.db.one("SELECT hours FROM bindings")["hours"] == 48
    assert "lotedit:hours:" + ITEM in actions(session)
    await send(callback="product:promotion:1")
    await send(callback="lotflag:auto_bump:" + ITEM)
    assert "lotedit:bump_interval:" + ITEM in actions(session)
    assert "v6:tplsave:1" not in actions(session)


async def test_own_rental_plugin_lists_both_types_and_requires_pool_for_new_extension(panel):
    ui, session, send = panel
    await send(callback="s:own-catalog")
    assert {
        "own:lots",
        "own:new:own_rent",
        "own:new:own_extend",
        "v6:calendar:7:0",
        "menu:plugins",
    } == actions(session)
    await send(callback="own:new:own_extend")
    assert not await send.fsm.get_state()
    assert "own:new:own_rent" in actions(session)
    binding(ui.db, item_id="pool", module="stock", fulfillment="own_rent", title="Пул")
    binding(ui.db, item_id="extension", module="stock", fulfillment="own_extend", title="Продление")
    binding(ui.db, item_id="stock", module="stock", title="Склад")
    await send(callback="own:lots")
    assert {"lot:pool", "lot:extension"} <= actions(session)
    assert "lot:stock" not in actions(session)
    await send(callback="own:new:own_extend")
    assert (await send.fsm.get_data())["binding_mode"] == "own_extend"
    await send(callback="ui:cancel")
    assert "lot:pool" in actions(session)


@pytest.mark.parametrize("mode", ["own_rent", "own_extend"])
async def test_own_rental_wizard_chooses_type_and_extension_links_to_pool(panel, mode):
    ui, session, send = panel
    binding(ui.db, item_id="pool", module="stock", fulfillment="own_rent", title="Пул")

    async def items():
        yield {**await ui.engine.market.item(ITEM), "name": "Своя аренда"}

    ui.engine.market.own_items = items
    await send(callback="own:new:" + mode)
    await send(callback="v6:picklot:0")
    assert (await send.fsm.get_data())["binding"]["fulfillment"] == mode
    await send("24")
    await send("Инструкция")
    row = ui.db.one("SELECT rowid rid,* FROM bindings WHERE item_id=?", (ITEM,))
    assert row["fulfillment"] == mode
    if mode == "own_extend":
        assert f"s:link-pool:{row['rid']}:1" in actions(session)
        await send(callback=f"s:link-pool:{row['rid']}:1")
        assert ui.db.one("SELECT pool_item FROM bindings WHERE item_id=?", (ITEM,))["pool_item"] == "pool"


@pytest.mark.parametrize("kind", ["empty", "search", "error", "timeout", "partial", "large"])
async def test_playerok_catalog_distinguishes_empty_search_failures_and_has_no_2000_cap(panel, kind):
    ui, session, send = panel

    async def items():
        if kind == "error":
            raise ServiceError("playerok_security_check")
        if kind == "timeout":
            raise TimeoutError()
        for i in range(2001 if kind == "large" else 0 if kind == "empty" else 1):
            yield {
                "id": ITEM if i == 0 else "item-" + str(i),
                "name": "Игра " + str(i),
                "user": {"id": ui.engine.market.user_id},
            }
        if kind == "partial":
            raise ServiceError("playerok_network")

    ui.engine.market.own_items = items
    await send(callback="bind:new")
    if kind == "search":
        await send(callback="v6:lotsearch")
        await send("неизвестная игра")
    text = session.calls[-1].text
    expected = {
        "empty": "пока нет товаров",
        "search": "ничего не найдено",
        "error": "Не удалось загрузить",
        "timeout": "не ответил вовремя",
        "partial": "часть товаров",
        "large": "2001",
    }[kind]
    assert expected in text
    assert {"v6:lots:refresh", "v6:lotmanual"} <= actions(session)
    if kind == "partial":
        assert "v6:picklot:0" in actions(session)
    if kind == "large":
        assert len((await send.fsm.get_data())["market_catalog"]) == 2001


@pytest.mark.parametrize("state,capability", [("processing", "cancel"), ("completed", "refill")])
@pytest.mark.parametrize("supported", [False, True])
async def test_smm_order_exposes_only_supported_supplier_actions(panel, state, capability, supported):
    ui, session, send = panel
    supplier, pid = configure(ui.engine, "twiboost")
    deal, token = await prepare(ui.engine, ui.engine.market, destination="https://t.me/example_public")
    await confirm(ui.engine, deal, token)
    await ui.engine.external.check(pid)
    catalog = ui.db.get("provider_catalog:" + str(pid))
    for service in catalog:
        service[capability] = supported
    ui.db.set("provider_catalog:" + str(pid), catalog)
    ui.db.execute("UPDATE provider_orders SET state=?", (state,))
    rid = ui.db.one("SELECT rowid rid FROM orders WHERE id=?", (deal.id,))["rid"]
    before = len(supplier.creates)
    await send(callback=f"x:order:{rid}")
    assert (f"x:action:{rid}:{capability}" in actions(session)) == supported
    assert not supplier.actions and len(supplier.creates) == before


async def test_split_card_does_not_offer_smm_specific_controls_or_copy(panel):
    ui, session, send = panel
    _, pid = configure(ui.engine)
    await send(callback=f"x:provider:{pid}")
    assert "Автовозврат SMM" not in session.calls[-1].text
    assert f"x:flag:{pid}:auto_refund" not in actions(session)


async def test_updates_are_compact_history_and_tools_are_separate_and_status_is_honest(panel):
    ui, session, send = panel
    ui.db.set("update_history", [{"tag": "v0.6.6", "status": "success", "finished_at": now()}])
    await send(callback="updates:home")
    assert {"updates:history", "updates:tools", "updates:check", "menu:account"} == actions(session)
    assert "По последней проверке" not in session.calls[-1].text
    assert "установлено" not in session.calls[-1].text
    await send(callback="updates:history")
    assert "установлено" in session.calls[-1].text and "updates:home" in actions(session)
    await send(callback="updates:tools")
    assert {"s:diagnostics", "s:update-status", "updates:toggle", "updates:home"} <= actions(session)
    ui.db.set("update_check_success_at", now())
    await send(callback="updates:home")
    assert "По последней проверке обновлений нет" in session.calls[-1].text
    ui.db.set("update_check_error", "GitHub временно недоступен.")
    await send(callback="updates:home")
    assert "По последней проверке обновлений нет" not in session.calls[-1].text


async def test_large_catalog_can_resume_after_timeout_without_losing_rows_or_repeating_ids(
    panel, monkeypatch
):
    ui, session, send = panel
    monkeypatch.setattr("shopbot.shop_ui.CATALOG_BATCH_PAGES", 1)

    class PagedMarket(type(ui.engine.market)):
        fail = False

        async def own_items_page(self, cursor=None):
            first = {"id": "one", "name": "Первая игра", "user": {"id": self.user_id}}
            if cursor is None:
                return [first], "next"
            if self.fail:
                raise TimeoutError()
            return [first, {"id": "two", "name": "Вторая игра", "user": {"id": self.user_id}}], None

    market = ui.engine.market
    market.__class__ = PagedMarket
    await send(callback="bind:new")
    assert "v6:lots:more" in actions(session)
    market.fail = True
    await send(callback="v6:lots:more")
    assert "v6:picklot:0" in actions(session) and "v6:lots:more" in actions(session)
    market.fail = False
    await send(callback="v6:lots:more")
    assert "v6:lots:more" not in actions(session)
    rows = (await send.fsm.get_data())["market_catalog"]
    assert [r["id"] for r in rows] == ["one", "two"]


async def test_catalog_continuation_drops_previous_account_rows_when_owner_changes(panel, monkeypatch):
    ui, _, send = panel
    monkeypatch.setattr("shopbot.shop_ui.CATALOG_BATCH_PAGES", 1)

    class PagedMarket(type(ui.engine.market)):
        async def own_items_page(self, cursor=None):
            return [
                {"id": self.user_id + "-item", "name": "Игра", "user": {"id": self.user_id}}
            ], self.user_id + "-cursor"

    market = ui.engine.market
    market.__class__ = PagedMarket
    await send(callback="bind:new")
    market.user_id = "new-owner"
    await send(callback="v6:lots:more")
    assert [r["id"] for r in (await send.fsm.get_data())["market_catalog"]] == ["new-owner-item"]


@pytest.mark.parametrize("end_cursor", [None, "", "same"])
async def test_single_playerok_catalog_page_validates_cursor_and_filters_ownership(end_cursor):
    api = Playerok.__new__(Playerok)
    api.user_id = "seller"
    api.profile = AsyncMock()
    api.graphql = AsyncMock(
        return_value={
            "items": {
                "edges": [
                    {"node": {"id": "one", "user": {"id": "seller"}}},
                    {"node": {"id": "other", "user": {"id": "other"}}},
                ],
                "pageInfo": {"hasNextPage": True, "endCursor": end_cursor},
            }
        }
    )
    with pytest.raises(ServiceError, match="playerok_pagination_loop"):
        await api.own_items_page("same")
    api.graphql.return_value["items"]["pageInfo"] = {"hasNextPage": False}
    rows, cursor = await api.own_items_page("same")
    assert [r["id"] for r in rows] == ["one"] and cursor is None
    assert api.graphql.call_args.args[1]["pagination"] == {"first": 24, "after": "same"}
