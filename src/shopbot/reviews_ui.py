"""Reviews from the store's synchronized orders; no unsupported public replies."""

import json
from datetime import datetime

from .models import now
from .order_progress import label
from .presentation import link, markup, safe


class ReviewsUI:
    async def reviews(self, message, data, state):
        context = await state.get_data()
        selected = context.get("reviews", {"rating": "all", "days": 30, "product": None, "page": 0})
        action = data.split(":")[1:]
        if action and action[0] == "rating":
            selected.update(rating=action[1], page=0)
        elif action and action[0] == "days":
            selected.update(days=int(action[1]), page=0)
        elif action and action[0] == "page":
            selected["page"] = max(0, int(action[1]))
        elif action and action[0] == "product":
            if action[1] == "all":
                selected.update(product=None, page=0)
            else:
                row = self.db.one("SELECT item_id FROM orders WHERE rowid=?", (int(action[1]),))
                if row:
                    selected.update(product=row["item_id"], page=0)
        elif action and action[0] == "refresh":
            if self.db.get("reviews_refresh", 0) <= now() - 60:
                self.db.set("reviews_refresh", now())
                rows = self.db.all(
                    "SELECT id FROM orders WHERE rating IS NOT NULL OR created_at>=? ORDER BY coalesce(completed_at,created_at) DESC LIMIT 200",
                    (now() - selected["days"] * 86400,),
                )
                self.db.set(
                    "reviews_pending", {"ids": [r["id"] for r in rows], "at": now(), "next": 0, "done": 0}
                )
        rows = self.db.all(
            "SELECT rowid rid,* FROM orders WHERE rating IS NOT NULL ORDER BY coalesce(completed_at,created_at) DESC",
        )
        products = {}
        matches = []
        for row in rows:
            cached = self.db.get("order_review:" + row["id"])
            review = json.loads(self.db.decrypt(cached)) if cached else {}
            if (review.get("at") or row["completed_at"] or row["created_at"]) < now() - selected[
                "days"
            ] * 86400:
                continue
            products.setdefault(row["item_id"], row)
            if selected["product"] and selected["product"] != row["item_id"]:
                continue
            if selected["rating"] == "low" and row["rating"] > 3:
                continue
            if selected["rating"] == "text" and not review.get("text"):
                continue
            matches.append((row, review))
        matches.sort(
            key=lambda pair: pair[1].get("at") or pair[0]["completed_at"] or pair[0]["created_at"],
            reverse=True,
        )
        page = min(selected["page"], max(0, (len(matches) - 1) // 3))
        selected["page"] = page
        await state.update_data(reviews=selected)
        text = f"<b>⭐ Отзывы покупателей</b>\n\nЗа {selected['days']} дней · найдено {len(matches)}\nПо заказам, загруженным в этот магазин.\n"
        pending = self.db.get("reviews_pending") or {}
        if pending.get("ids"):
            text += "\n🔄 Отзывы обновляются в фоне.\n"
        elif self.db.get("reviews_synced"):
            text += "\n🕒 Сверка: " + self.engine.expiry(self.db.get("reviews_synced")) + "\n"

        def mark(label_text, active):
            return ("• " + label_text) if active else label_text

        keys = [
            [
                (mark("Все", selected["rating"] == "all"), "reviews:rating:all"),
                (mark("1–3 ⭐", selected["rating"] == "low"), "reviews:rating:low"),
                (mark("С текстом", selected["rating"] == "text"), "reviews:rating:text"),
            ],
            [
                (mark("7 дней", selected["days"] == 7), "reviews:days:7"),
                (mark("30 дней", selected["days"] == 30), "reviews:days:30"),
                (mark("90 дней", selected["days"] == 90), "reviews:days:90"),
            ],
        ]
        for row, review in matches[page * 3 : page * 3 + 3]:
            entry = (
                f"\n<b>{row['rating']} ⭐ · {safe(row['buyer_name'], 60)}</b>\n"
                f"{safe(row['title'], 120)}\n"
                f"{safe(review.get('text') or 'Без текста', 400)}\n"
                + link("Заказ", "deal/" + row["id"])
                + " · "
                + link("Чат", "chats/" + row["chat_id"])
                + "\n"
            )
            if len(text) + len(entry) <= 3950:
                text += entry
        if selected["product"]:
            keys.append([("📦 Все товары", "reviews:product:all")])
        else:
            # Product selection is paged too; don't silently hide products after the first page.
            keys.append([("📦 По товару", "reviews:products:0")])
        if action and action[0] == "products":
            offset = max(0, int(action[1]))
            products = list(products.values())
            text = "<b>📦 Отзывы по товару</b>\n\nВыберите товар ↓"
            keys = [
                [(r["title"][:55], "reviews:product:" + str(r["rid"]))] for r in products[offset : offset + 8]
            ]
            if offset:
                keys.append([("←", f"reviews:products:{max(0, offset - 8)}")])
            if offset + 8 < len(products):
                keys.append([("→", f"reviews:products:{offset + 8}")])
            keys.append([("‹ Отзывы", "reviews:home")])
        else:
            pages = []
            if page:
                pages.append(("←", f"reviews:page:{page - 1}"))
            if (page + 1) * 3 < len(matches):
                pages.append(("→", f"reviews:page:{page + 1}"))
            if pages:
                keys.append(pages)
            keys += [[("🔄 Обновить", "reviews:refresh")], [("‹ Профиль", "menu:profile")]]
        return await message.answer(
            text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=markup(keys)
        )

    async def order_history(self, message, rid):
        order = self.db.one("SELECT * FROM orders WHERE rowid=?", (rid,))
        if not order:
            return
        events = self.db.all(
            "SELECT * FROM order_timeline WHERE order_id=? ORDER BY id DESC LIMIT 30", (order["id"],)
        )
        text = "<b>🕒 История заказа</b>\n\n" + safe(order["title"], 200) + "\n"
        last_label = None
        for event in events:
            text_label = label(event["state"])
            if text_label == last_label:
                continue
            last_label = text_label
            text += (
                "\n"
                + datetime.fromtimestamp(event["created_at"], self.engine.tz).strftime("%d.%m %H:%M")
                + " · "
                + safe(text_label)
            )
        if not events:
            text += "\nИстория этапов появится после следующего изменения заказа."
        return await message.answer(
            text, parse_mode="HTML", reply_markup=markup([[("‹ Заказ", "order:" + order["id"])]])
        )
