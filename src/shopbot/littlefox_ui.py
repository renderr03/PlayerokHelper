"""Telegram UI for LittleFox digital catalog supplier."""

from __future__ import annotations

import asyncio
import sqlite3
import uuid

from .listing_policy import auto_hide_external
from .littlefox import total_kopeks, unit_price_kopeks
from .models import ServiceError, money
from .navigation import buttons
from .seller_ui import _short_label


class LittleFoxUI:
    async def lf_home(self, message):
        configured = bool(
            self.db.get("littlefox_token") or getattr(self.engine.littlefox, "configured", False)
        )
        count = self.db.one("SELECT count(*) n FROM bindings WHERE fulfillment='littlefox'")["n"]
        bal = self.db.get("littlefox_balance") or {}
        lines = [
            "🦊 LittleFox — автозакупка товаров",
            "",
            "Покупка цифровых товаров с вашего баланса LittleFox после оплаты на Playerok.",
            "",
            f"📦 Настроено товаров: {count}",
        ]
        if bal and configured:
            lines.append(
                f"💰 Баланс: {bal.get('balance', '0.00')} ₽ (в резерве: {bal.get('held', '0.00')} ₽)"
            )
        elif configured:
            lines.append("🔌 Ключ сохранён. Баланс обновится при следующей проверке.")
        else:
            lines.append("🔑 Добавьте API-ключ LittleFox из бота @littlefox_bot (Профиль → API ключ).")
        await message.answer(
            "\n".join(lines),
            reply_markup=buttons(
                [
                    ("📦 Мои товары LittleFox", "lf:lots"),
                    ("➕ Добавить товар", "lf:new"),
                    ("🧪 Тестовая покупка (1 ₽)", "lf:test"),
                    (
                        "🔑 Заменить ключ LittleFox" if configured else "🔑 Подключить LittleFox",
                        "connect:key:littlefox",
                    ),
                    ("‹ Назад", "menu:plugins"),
                ]
            ),
        )

    async def lf_catalog(self, message, state, page: int = 0):
        data = await state.get_data()
        query = (data.get("lf_query") or "").strip().casefold()
        catalog = self.db.get("littlefox_catalog") or []
        if not catalog and getattr(self.engine.littlefox, "configured", False):
            try:
                async with asyncio.timeout(12):
                    items = await self.engine.littlefox.all_products()
                catalog = [
                    {
                        "id": int(p["id"]),
                        "name": str(p.get("name") or ""),
                        "price_kopeks": int(p["price_kopeks"]),
                        "stock": p.get("stock"),
                        "stock_unlimited": bool(p.get("stock_unlimited")),
                        "available": bool(p.get("available")),
                        "is_test": bool(p.get("is_test")),
                        "wholesale_tiers": p.get("wholesale_tiers") or [],
                    }
                    for p in items[:500]
                ]
                self.db.set("littlefox_catalog", catalog)
            except (ServiceError, TimeoutError, KeyError, ValueError, TypeError):
                catalog = []
        rows = [
            r
            for r in catalog
            if not r.get("is_test")
            and (not query or query in (str(r.get("id", "")) + " " + r.get("name", "")).casefold())
        ]
        page = max(0, min(page, max(0, (len(rows) - 1) // 12)))
        keys = []
        for r in rows[page * 12 : (page + 1) * 12]:
            stock_txt = "∞" if r.get("stock_unlimited") else str(r.get("stock") or 0)
            label = f"{_short_label(r['name'], 24)} · {money(r['price_kopeks'])} ({stock_txt})"
            keys.append((label, f"lf:prod:{r['id']}"))
        keys.append(("🔎 Найти товар", "lf:search"))
        if query:
            keys.append(("✖ Сбросить поиск", "lf:search-clear"))
        if page:
            keys.append(("←", f"lf:pick:{page - 1}"))
        if (page + 1) * 12 < len(rows):
            keys.append(("→", f"lf:pick:{page + 1}"))
        keys.append(("✏️ Ввести ID вручную", "lf:manual-id"))
        keys.append(("‹ Назад", "lf:home"))
        await message.answer(
            f"🦊 Каталог LittleFox · {len(rows)} позиций · стр. {page + 1}"
            + (f"\n🔎 Поиск: {data.get('lf_query')}" if query else "")
            + (
                "\n\nВыберите товар для привязки:" if rows else "\n\nТовары не найдены или ключ не подключён."
            ),
            reply_markup=buttons(keys),
        )

    async def lf_start_wizard(self, message, state, item_id: str, title: str):
        await state.update_data(
            lf_wizard={"item_id": item_id, "title": title},
            lf_query="",
        )
        await state.set_state(None)
        return await self.lf_catalog(message, state, 0)

    async def lf_quantity_prompt(self, message, state, product_id: int):
        from .telegram_ui import Form

        data = await state.get_data()
        wizard = data.get("lf_wizard") or {}
        if not wizard.get("item_id"):
            return await message.answer(
                "Начните добавление товара заново.", reply_markup=buttons([("‹ Назад", "lf:home")])
            )
        catalog = {int(p["id"]): p for p in (self.db.get("littlefox_catalog") or [])}
        product = catalog.get(int(product_id))
        if not product and getattr(self.engine.littlefox, "configured", False):
            try:
                product = await self.engine.littlefox.product(int(product_id))
            except ServiceError:
                product = None
        if not product:
            raise ValueError("Товар LittleFox не найден")
        wizard["product_id"] = int(product["id"])
        wizard["product_name"] = str(product.get("name") or f"#{product_id}")
        wizard["price_kopeks"] = int(product["price_kopeks"])
        wizard["wholesale_tiers"] = product.get("wholesale_tiers") or []
        await state.update_data(lf_wizard=wizard, edit="lf:qty")
        await state.set_state(Form.value)
        await message.answer(
            f"🦊 {wizard['product_name']}\nЦена за 1 шт.: {money(wizard['price_kopeks'])}\n\n"
            "Выберите количество единиц в одном заказе Playerok или введите число от 1 до 100:",
            reply_markup=buttons(
                [
                    ("1 шт.", "lf:qty:1"),
                    ("2 шт.", "lf:qty:2"),
                    ("5 шт.", "lf:qty:5"),
                    ("10 шт.", "lf:qty:10"),
                    ("‹ Назад", "lf:pick:0"),
                ]
            ),
        )

    async def lf_preview_save(self, message, state, quantity: int):
        if not 1 <= int(quantity) <= 100:
            raise ValueError("Количество от 1 до 100")
        data = await state.get_data()
        wizard = data.get("lf_wizard") or {}
        if not wizard.get("item_id") or not wizard.get("product_id"):
            raise ValueError("Начните добавление товара заново")
        token = uuid.uuid4().hex[:12]
        wizard["quantity"] = int(quantity)
        wizard["token"] = token
        unit = unit_price_kopeks(wizard, int(quantity))
        total = total_kopeks(wizard, int(quantity))
        await state.set_state(None)
        await state.update_data(lf_wizard=wizard)
        await message.answer(
            f"📦 {wizard['title']}\n\n"
            f"🦊 LittleFox: {wizard['product_name']} (#{wizard['product_id']})\n"
            f"🔢 Количество: {quantity} шт. (по {money(unit)}, итого {money(total)})\n\n"
            "После сохранения автовыдача включится автоматически.",
            reply_markup=buttons([("✅ Сохранить товар", "lf:save:" + token), ("✖️ Отмена", "ui:cancel")]),
        )

    async def lf_callback(self, message, data: str, state) -> bool:
        if not data.startswith("lf:"):
            return False
        parts = data.split(":")
        action = parts[1]
        if action == "home":
            await self.lf_home(message)
        elif action == "lots":
            await self.bindings_menu(message, "littlefox", state)
        elif action == "new":
            await self.bind_start(message, state, mode="littlefox")
        elif action == "pick":
            await self.lf_catalog(message, state, int(parts[2]))
        elif action == "search":
            from .telegram_ui import Form

            await state.set_state(Form.value)
            await state.update_data(edit="lf:search")
            await message.answer("Введите часть названия или ID товара LittleFox; '-' — сбросить:")
        elif action == "search-clear":
            await state.update_data(lf_query="")
            await self.lf_catalog(message, state, 0)
        elif action == "manual-id":
            from .telegram_ui import Form

            await state.set_state(Form.value)
            await state.update_data(edit="lf:manual_id")
            await message.answer("Введите числовой ID товара в LittleFox:")
        elif action == "prod":
            await self.lf_quantity_prompt(message, state, int(parts[2]))
        elif action == "qty":
            await self.lf_preview_save(message, state, int(parts[2]))
        elif action == "save":
            ctx = await state.get_data()
            wizard = ctx.get("lf_wizard") or {}
            if wizard.get("token") != parts[2]:
                raise ValueError("Предпросмотр устарел")
            try:
                self.db.execute(
                    "INSERT INTO bindings(item_id,title,module,fulfillment,product_id,quantity,max_cost,instruction,paused) "
                    "VALUES (?,?,'stock','littlefox',?,?,0,'',0)",
                    (wizard["item_id"], wizard["title"], wizard["product_id"], wizard["quantity"]),
                )
            except sqlite3.IntegrityError:
                await state.clear()
                await message.answer("Этот товар уже привязан. Откройте его в каталоге.")
                return True
            self.db.set("auto_cost:" + wizard["item_id"], True)
            await state.clear()
            await message.answer(
                "✅ Товар LittleFox сохранён\n\n⚡ Автовыдача работает автоматически после оплаты."
            )
            await self.lot(message, wizard["item_id"])
        elif action == "editqty":
            from .telegram_ui import Form

            row = self.db.one(
                "SELECT item_id FROM bindings WHERE rowid=? AND fulfillment='littlefox'", (int(parts[2]),)
            )
            if not row:
                raise ValueError("Товар не найден")
            await state.set_state(Form.value)
            await state.update_data(edit="lf:editqty", item_id=row["item_id"])
            await message.answer("Введите количество единиц LittleFox на 1 заказ (от 1 до 100):")
        elif action == "vis":
            row = self.db.one(
                "SELECT rowid rid,* FROM bindings WHERE rowid=? AND fulfillment='littlefox'", (int(parts[2]),)
            )
            if not row:
                raise ValueError("Товар не найден")
            enabled = auto_hide_external(self.db, row["item_id"])
            if enabled:
                self.db.set("external_auto_hide:" + row["item_id"], False)
                await self.lot(message, row["item_id"], "details")
            else:
                token = uuid.uuid4().hex[:12]
                await state.update_data(lf_vis_confirm=token, lf_vis_item=row["item_id"])
                await message.answer(
                    "⚠️ Включить автоснятие лота при отсутствии товара или средств в LittleFox?\n\n"
                    "При сбое или нулевом остатке бот временно снимет объявление с продажи на Playerok.",
                    reply_markup=buttons(
                        [
                            ("✅ Подтвердить", "lf:visyes:" + token),
                            ("‹ Назад", f"product:details:{row['rid']}"),
                        ]
                    ),
                )
        elif action == "visyes":
            ctx = await state.get_data()
            if ctx.get("lf_vis_confirm") != parts[2] or not ctx.get("lf_vis_item"):
                raise ValueError("Подтверждение устарело")
            item_id = ctx["lf_vis_item"]
            self.db.set("external_auto_hide:" + item_id, True)
            await state.update_data(lf_vis_confirm=None, lf_vis_item=None)
            await self.lot(message, item_id, "details")
        elif action == "test":
            if not getattr(self.engine.littlefox, "configured", False):
                await message.answer(
                    "🔑 Сначала подключите API-ключ LittleFox.",
                    reply_markup=buttons(
                        [("🔑 Подключить LittleFox", "connect:key:littlefox"), ("‹ Назад", "lf:home")]
                    ),
                )
                return True
            products = await self.engine.littlefox.all_products(available=True)
            test_item = next((p for p in products if p.get("is_test")), None)
            if not test_item:
                await message.answer(
                    "Тестовый товар в каталоге LittleFox сейчас не найден.",
                    reply_markup=buttons([("‹ Назад", "lf:home")]),
                )
                return True
            nonce = uuid.uuid4().hex[:12]
            await state.update_data(
                lf_test={
                    "nonce": nonce,
                    "product_id": int(test_item["id"]),
                    "price": int(test_item["price_kopeks"]),
                }
            )
            await message.answer(
                f"🧪 Тестовая покупка LittleFox\n\n"
                f"Товар: {test_item.get('name', 'Test')} (#{test_item['id']})\n"
                f"Списание с баланса: {money(int(test_item['price_kopeks']))}\n\n"
                "Вернёт тестовую пару логин/пароль без реального аккаунта.",
                reply_markup=buttons([("✅ Выполнить тест", "lf:testrun:" + nonce), ("‹ Назад", "lf:home")]),
            )
        elif action == "testrun":
            ctx = await state.get_data()
            test = ctx.get("lf_test") or {}
            if test.get("nonce") != parts[2]:
                raise ValueError("Подтверждение устарело")
            await state.update_data(lf_test=None)
            result = await self.engine.littlefox.create_order(
                test["product_id"],
                1,
                max(100, int(test["price"])),
                "test-" + parts[2],
                "playerok:lftest:" + parts[2],
            )
            await message.answer(
                f"🧪 Результат теста LittleFox\n\n"
                f"Заказ: {result.get('id', '—')}\n"
                f"Статус: {result.get('status', '—')}\n"
                f"Выдача: {(result.get('delivery_data') or 'в обработке')[:400]}",
                reply_markup=buttons([("‹ Назад", "lf:home")]),
            )
        else:
            raise ValueError("Раздел LittleFox больше не доступен")
        return True

    async def lf_value(self, message, state, key: str, text: str, context: dict):
        if key == "lf:search":
            await state.set_state(None)
            await state.update_data(lf_query="" if text == "-" else text)
            return await self.lf_catalog(message, state, 0)
        if key == "lf:manual_id":
            pid = int(text)
            if pid <= 0:
                raise ValueError()
            return await self.lf_quantity_prompt(message, state, pid)
        if key == "lf:qty":
            return await self.lf_preview_save(message, state, int(text))
        if key == "lf:editqty":
            qty = int(text)
            if not 1 <= qty <= 100:
                raise ValueError()
            item_id = context["item_id"]
            self.db.execute("UPDATE bindings SET quantity=? WHERE item_id=?", (qty, item_id))
            await state.set_state(None)
            return await self.lot(message, item_id, "delivery")
        raise ValueError("Неизвестное поле LittleFox")
