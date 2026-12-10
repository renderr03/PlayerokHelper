"""Compact product cards; existing transaction handlers remain authoritative."""

from uuid import uuid4

from .listing_policy import auto_hide_external
from .lot_settings import CONFIRM_ONLY, remove_lot
from .lot_settings import mode as lot_mode
from .models import money, now
from .navigation import context
from .seller_ui import MODE_NAMES
from .ui_texts import issue_text


async def change_lot(ui, message, data, state):
    action, value = data.split(":", 1)
    confirmed = action == "lotchange_yes"
    if confirmed:
        offer = (await state.get_data()).get("lot_change") or {}
        await state.update_data(lot_change=None)
        if offer.get("nonce") != value or offer["expires"] < now():
            return await message.answer("Откройте карточку товара и выберите действие заново.")
        item_id, action = offer["item_id"], offer["action"]
    elif action == "lotmode":
        flag, item_id = value.split(":", 1)
        action = "mark_only" if flag == "1" else "auto_delivery"
    else:
        item_id = value

    row = ui.db.one("SELECT rowid rid,* FROM bindings WHERE item_id=?", (item_id,))
    if not row:
        return await ui.bindings_menu(message, state=state)
    section = "details" if action == "lotremove" else "delivery"
    back = f"product:{section}:{row['rid']}"
    if not confirmed:
        offers = {
            "lotremove": (
                "🗑 Удалить товар из бота?",
                "Бот перестанет обрабатывать новые заказы и продвигать этот лот. "
                "Объявление останется в Playerok. История заказов и остатки сохранятся.",
                "🗑 Удалить из бота",
            ),
            "mark_only": (
                "✅ Только подтверждение",
                "После оплаты бот отметит новый заказ выполненным. "
                "Товар передаёт продавец. Настройки выдачи сохранятся для возврата к прежнему режиму.",
                "✅ Включить",
            ),
            "auto_delivery": (
                "📦 Вернуть автовыдачу?",
                "Для новых заказов будет использоваться способ «"
                + MODE_NAMES[row["fulfillment"] or row["module"]]
                + "».",
                "✅ Вернуть автовыдачу",
            ),
        }
        title, instructions, label = offers[action]
        nonce = uuid4().hex[:12]
        await state.update_data(
            lot_change={"nonce": nonce, "expires": now() + 300, "item_id": item_id, "action": action}
        )
        return await message.answer(
            f"{title}\n\n{row['title'] or 'Товар'}\n\n{instructions}",
            reply_markup=ui.external_lot_keys(
                [(label, "lotchange_yes:" + nonce), ("‹ Назад", back)], item_id
            ),
        )
    if action == "lotremove":
        problem = (
            "Бот сейчас меняет видимость лота. Повторите удаление через несколько секунд."
            if ui.engine._lock("visibility:" + item_id).locked()
            else remove_lot(ui.db, item_id)
        )
        parent = (await state.get_data()).get("_lot_parent", "bindings:all")
        return await message.answer(
            "⏳ " + problem if problem else "✅ Товар удалён из бота",
            reply_markup=ui.external_lot_keys(
                [("‹ К товару", back)] if problem else [("📦 К товарам", parent)], item_id
            ),
        )
    ui.db.execute(
        "UPDATE bindings SET confirm_only=?,healthy_count=0,hide_reason=NULL WHERE item_id=?",
        (action == "mark_only", item_id),
    )
    return await product_card(ui, message, item_id, section)


async def product_card(ui, message, item_id, section=None):
    ui.engine.refresh_delivery_hold(item_id)
    row = ui.db.one("SELECT rowid rid,* FROM bindings WHERE item_id=?", (item_id,))
    if not row:
        panel = context.get()
        if panel:
            panel.parent = "bindings:all"
            panel.persist()
        return await message.answer("📦 Товар больше не доступен. Откройте каталог товаров.")
    rid, mode = row["rid"], lot_mode(row)
    confirm_only = mode == CONFIRM_ONLY
    external = mode in {"stars", "smm"}
    binding = ui.engine.external.binding(item_id) if external else row
    panel = context.get()
    if section is None:
        route = panel.route.split(":") if panel else []
        section = route[1] if len(route) == 3 and route[0] == "product" and route[2] == str(rid) else "home"
    if section not in {"home", "delivery", "promotion", "details"}:
        raise ValueError("Раздел товара больше не доступен")
    default_parent = (
        "x:catalog:" + mode
        if external
        else "lf:lots"
        if mode == "littlefox"
        else "own:lots"
        if mode in {"own_rent", "own_extend"}
        else "kosell:lots"
        if mode in {"kosell", "extend"}
        else "bindings:all"
    )
    catalog_parents = {
        "bindings:all",
        "x:catalog:stars",
        "x:catalog:smm",
        "kosell:lots",
        "own:lots",
        "lf:lots",
    }
    parent = default_parent
    if panel and section == "home":
        state_data = await panel.state.get_data()
        if panel.parent in catalog_parents:
            parent = panel.parent
            await panel.state.update_data(_lot_parent=parent)
        elif state_data.get("_lot_parent") in catalog_parents:
            parent = state_data["_lot_parent"]
    if panel:
        panel.route = "lot:" + item_id if section == "home" else f"product:{section}:{rid}"
        panel.parent = parent if section == "home" else "lot:" + item_id
        panel.persist()
    title = {
        "home": "📦",
        "delivery": "⚙️ Обработка заказа ·" if confirm_only else "⚙️ Выдача ·",
        "promotion": "🚀 Продвижение ·",
        "details": "🧰 Дополнительно ·",
    }[section]
    lines = [
        f"{title} {row['title'] or 'Товар'}",
        "",
        MODE_NAMES[mode] if confirm_only else "🎮 " + MODE_NAMES.get(mode, mode),
    ]
    keys = []
    if section == "home":
        lines += [
            "⏸ Обработка остановлена · откройте настройки выдачи"
            if row["paused"]
            else "⚡ Отметка выполнения после оплаты"
            if confirm_only
            else "⚡ Автовыдача после оплаты"
        ]
        if row["hide_reason"]:
            lines.append("📌 " + issue_text(row["hide_reason"]))
        if external:
            provider = ui.engine.external.provider(binding["provider_id"])
            lines += [
                "🔌 "
                + provider["title"]
                + (
                    " · закупки включены"
                    if ui.engine.external.enabled(provider)
                    else " · закупки приостановлены"
                ),
                f"📦 В одной покупке: {binding['quantity']}",
            ]
        elif mode == "littlefox":
            lines.append(f"🦊 Товар LittleFox: #{row['product_id']} · {int(row.get('quantity') or 1)} шт.")
        elif mode in {"stock", "own_rent"}:
            table = "stock" if mode == "stock" else "own_accounts"
            count = ui.db.one(f"SELECT count(*) n FROM {table} WHERE item_id=? AND state='free'", (item_id,))[
                "n"
            ]
            lines.append(f"🔑 Свободных позиций: {count}")
        if mode in {"kosell", "extend", "own_rent", "own_extend"}:
            lines.append(f"🕒 Срок: {row['hours']} ч.")
        if mode == "own_extend" and not row["pool_item"]:
            lines.append("🔗 Выберите пул в настройках выдачи.")
        keys = [
            ("⚙️ Обработка заказа" if confirm_only else "⚙️ Настроить выдачу", f"product:delivery:{rid}"),
            ("💬 Сообщения покупателям", "scope:" + item_id),
            ("🚀 Продвижение", f"product:promotion:{rid}"),
            ("🧰 Дополнительно", f"product:details:{rid}"),
        ]
        if not confirm_only:
            keys.append(("👁 Предпросмотр выдачи", "preview:lot:" + item_id))
        if (
            external
            and not auto_hide_external(ui.db, item_id)
            and (row["hidden_by_bot"] or ui.db.get("visibility_intent:" + item_id) == "hide")
        ):
            lines += [
                "",
                "📌 Ранее бот отправлял снятие товара. Откройте Playerok и восстановите продажу, когда будете готовы.",
            ]
    elif section == "delivery":
        if confirm_only:
            lines += [
                "",
                "После оплаты бот отметит заказ выполненным. Товар передаёт продавец.",
                "Режим применяется к новым заказам.",
            ]
            keys.append(("📦 Вернуть автовыдачу", "lotmode:0:" + item_id))
        elif external:
            lines += [
                f"📦 В одной покупке: {binding['quantity']}",
            ]
            keys = [
                (label, f"x:lotedit:{rid}:{field}")
                for field, label in [
                    ("quantity", "📦 Количество"),
                    ("instruction", "📝 Инструкция"),
                ]
            ]
            keys.append(("🔌 Поставщик", f"x:provider:{binding['provider_id']}"))
        else:
            if mode == "littlefox":
                lines += [
                    f"🦊 ID товара LittleFox: {row['product_id']}",
                    f"🔢 В одной покупке: {int(row.get('quantity') or 1)} шт.",
                ]
                keys.append(("🔢 Количество", f"lf:editqty:{rid}"))
                keys.append(("📝 Инструкция", "lotedit:instruction:" + item_id))
            else:
                if mode in {"kosell", "extend"}:
                    lines += [
                        f"🎮 Игра KOSell: {row['product_id']}",
                    ]
                if mode != "stock":
                    lines.append(f"🕒 Срок: {row['hours']} ч.")
                    keys.append(("🕒 Изменить срок", "lotedit:hours:" + item_id))
                keys.append(("📝 Инструкция", "lotedit:instruction:" + item_id))
                if mode == "own_rent":
                    keys.append(("🔑 Аккаунты пула", f"s:pool:{rid}:0"))
                elif mode == "own_extend":
                    keys.append(("🔗 Выбрать пул для продления", f"s:pool-target:{rid}:0"))
                elif mode == "stock":
                    keys.append(("📥 Загрузить товары", "stock:" + item_id))
        if not confirm_only:
            lines += ["", "📝 Инструкция:", row["instruction"] or "Не задана"]
            keys.append(("✅ Только подтверждение", "lotmode:1:" + item_id))
    elif section == "promotion":
        lines += ["", "Платные действия выполняются только в пределах включённых лимитов магазина."]
        keys = [
            (
                "🔄 Автовыставление: " + ("🟢 вкл" if row["auto_restore"] else "⚪ выкл"),
                "lotflag:auto_restore:" + item_id,
            ),
            (
                "🚀 Автоподнятие: " + ("🟢 вкл" if row["auto_bump"] else "⚪ выкл"),
                "lotflag:auto_bump:" + item_id,
            ),
            ("🕒 Интервал поднятия", "lotedit:bump_interval:" + item_id),
        ]
    else:
        lines += ["", "ID товара: " + item_id]
        margin = ui.db.get("margin:" + item_id) or {}
        if margin.get("known"):
            rec = margin.get("recommended_price")
            lines += [
                f"📊 Маржа: {money(margin['margin'])} ({margin.get('margin_pct', 0)}%)",
                f"Закупка: {money(margin['cost'])} · Цена: {money(margin['price'])}"
                + (f"\n💡 Рекомендуемая цена: {money(rec)}" if rec else ""),
            ]
        keys = (
            [
                ("💰 Рассчитать цену", f"v6:price:{rid}"),
                ("📋 Сохранить шаблон", f"v6:tplsave:{rid}"),
            ]
            if not confirm_only
            else []
        )
        if mode == "littlefox":
            keys.append(
                (
                    "📦 Автоснятие: " + ("🟢 вкл" if auto_hide_external(ui.db, item_id) else "⚪ выкл"),
                    f"lf:vis:{rid}",
                )
            )
        if external:
            lines += [
                f"Услуга: {binding['service_id'] or 'Telegram Stars'}",
                "Сайты: " + (", ".join(binding["domains"]) or "username Telegram"),
            ]
            keys.append(
                (
                    "📦 Автоснятие: " + ("🟢 вкл" if auto_hide_external(ui.db, item_id) else "⚪ выкл"),
                    f"x:visibility:{rid}",
                )
            )
            if mode == "smm":
                keys += [
                    ("🌐 Разрешённые сайты", f"x:lotedit:{rid}:domains"),
                    ("🧩 ID услуги", f"x:lotedit:{rid}:service_id"),
                ]
            lines += [
                "",
                "Автоснятие управляет продажей отдельно от паузы выдачи. Глобальная пауза магазина действует отдельно.",
            ]
        keys.append(("🗑 Удалить из бота", "lotremove:" + item_id))
    keys.append(
        (
            "‹ К товарам" if section == "home" else "‹ К товару",
            parent if section == "home" else "lot:" + item_id,
        )
    )
    await message.answer("\n".join(lines), reply_markup=ui.external_lot_keys(keys, item_id))
