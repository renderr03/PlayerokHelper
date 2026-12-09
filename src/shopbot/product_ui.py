"""Compact product cards; existing transaction handlers remain authoritative."""

from .listing_policy import auto_hide_external
from .models import money
from .navigation import context
from .seller_ui import MODE_NAMES
from .ui_texts import issue_text


async def product_card(ui, message, item_id, section=None):
    ui.engine.refresh_delivery_hold(item_id)
    row = ui.db.one("SELECT rowid rid,* FROM bindings WHERE item_id=?", (item_id,))
    if not row:
        panel = context.get()
        if panel:
            panel.parent = "bindings:all"
            panel.persist()
        return await message.answer("📦 Товар больше не доступен. Откройте каталог товаров.")
    rid, mode = row["rid"], row["fulfillment"] or row["module"]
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
        "delivery": "⚙️ Выдача ·",
        "promotion": "🚀 Продвижение ·",
        "details": "🧰 Дополнительно ·",
    }[section]
    lines = [f"{title} {row['title'] or 'Товар'}", "", "🎮 " + MODE_NAMES.get(mode, mode)]
    keys = []
    if section == "home":
        lines += [
            "⏸ Обработка остановлена · откройте настройки выдачи"
            if row["paused"]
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
            ("⚙️ Настроить выдачу", f"product:delivery:{rid}"),
            ("💬 Сообщения покупателям", "scope:" + item_id),
            ("🚀 Продвижение", f"product:promotion:{rid}"),
            ("🧰 Дополнительно", f"product:details:{rid}"),
            ("👁 Предпросмотр выдачи", "preview:lot:" + item_id),
        ]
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
        if external:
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
        lines += ["", "📝 Инструкция:", row["instruction"] or "Не задана"]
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
        keys = [
            ("💰 Рассчитать цену", f"v6:price:{rid}"),
            ("📋 Сохранить шаблон", f"v6:tplsave:{rid}"),
        ]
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
    keys.append(
        (
            "‹ К товарам" if section == "home" else "‹ К товару",
            parent if section == "home" else "lot:" + item_id,
        )
    )
    await message.answer("\n".join(lines), reply_markup=ui.external_lot_keys(keys, item_id))
