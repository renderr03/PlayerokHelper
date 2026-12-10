from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from .alerts import Alerts
from .checks import recovery_item
from .db import Database
from .external import MODES, External
from .littlefox import LittleFox, total_kopeks
from .lot_settings import CONFIRM_ONLY
from .lot_settings import mode as lot_mode
from .loyalty import Loyalty
from .models import Deal, ServiceError, money, now, playerok_read_issue, rub, timestamp
from .order_binding import resolve as resolve_binding
from .purchase_limits import apply as apply_purchase_limits
from .purchase_limits import automatic as automatic_limits
from .purchase_limits import budget as purchase_budget
from .rentals import Rentals
from .ui_texts import issue_text
from .wallets import affordable, charge, number, rate, wallet

TERMINAL = {"delivered", "marked_sent", "historical", "ignored", "cancelled", "failed", "review"}
CONFIRMED = {"CONFIRMED", "CONFIRMED_AUTOMATICALLY"}


class Engine:
    def __init__(self, db: Database, market, kosell, timezone="Europe/Moscow", littlefox=None):
        self.db, self.market, self.kosell = db, market, kosell
        self.littlefox = littlefox if littlefox is not None else LittleFox()
        self.tz = ZoneInfo(timezone)
        self._locks: dict[str, asyncio.Lock] = {}
        self._purchase_lock = asyncio.Lock()
        self.external = External(self)
        self.automatic_delivery_defaults()

    def _lock(self, key: str) -> asyncio.Lock:
        if len(self._locks) > 512:
            for k in [name for name, lock in self._locks.items() if not lock.locked()]:
                del self._locks[k]
                if len(self._locks) <= 256:
                    break
        return self._locks.setdefault(key, asyncio.Lock())

    def automatic_delivery_defaults(self):
        if self.db.get("automatic_delivery_v068"):
            return
        pending = self.db.get("visibility_test_pending") or {}
        with self.db.transaction():
            for binding in self.db.all("SELECT item_id,max_cost FROM bindings WHERE paused=1"):
                item_id = binding["item_id"]
                held = self.db.one(
                    "SELECT id FROM orders WHERE item_id=? AND (cost>? OR stage='review') LIMIT 1",
                    (item_id, binding["max_cost"]),
                )
                if not held and (not isinstance(pending, dict) or pending.get("item_id") != item_id):
                    self.db.execute("UPDATE bindings SET paused=0 WHERE item_id=?", (item_id,))
                elif held:
                    self.db.set("delivery_hold:" + item_id, "limits")
            self.db.execute("UPDATE providers SET enabled=1 WHERE checked_revision=revision AND checked_at>0")
            self.db.set("automatic_delivery_v068", True)

    def refresh_delivery_hold(self, item_id):
        if self.db.get("delivery_hold:" + item_id) != "limits":
            return
        if automatic_limits(self.db, item_id):
            for row in self.db.all("SELECT stage,cost,price FROM orders WHERE item_id=?", (item_id,)):
                if (
                    row["stage"] in {"review", "rent_pending", "extending", "lf_pending", "lf_polling"}
                    or row["cost"] is not None
                    and row["cost"] > purchase_budget(self.db, row["price"])
                ):
                    return
            for row in self.db.all(
                "SELECT p.state,p.cost_rub,o.price FROM provider_orders p JOIN orders o ON o.id=p.order_id "
                "WHERE o.item_id=?",
                (item_id,),
            ):
                if (
                    row["state"] in {"creating", "review", "partial"}
                    or row["cost_rub"] is not None
                    and row["cost_rub"] > purchase_budget(self.db, row["price"])
                ):
                    return
            self.db.execute("UPDATE bindings SET paused=0 WHERE item_id=?", (item_id,))
            self.db.set("delivery_hold:" + item_id, None)
            return
        binding = self.db.one("SELECT max_cost FROM bindings WHERE item_id=?", (item_id,))
        for row in self.db.all(
            "SELECT p.native_amount,p.currency,e.max_native,e.currency expected_currency FROM provider_orders p "
            "JOIN orders o ON o.id=p.order_id JOIN external_bindings e ON e.item_id=o.item_id "
            "WHERE o.item_id=? AND p.native_amount IS NOT NULL",
            (item_id,),
        ):
            if row["currency"] != row["expected_currency"] or number(row["native_amount"]) > number(
                row["max_native"]
            ):
                return
        if binding and not self.db.one(
            "SELECT id FROM orders WHERE item_id=? AND (cost>? OR stage='review') LIMIT 1",
            (item_id, binding["max_cost"]),
        ):
            self.db.execute("UPDATE bindings SET paused=0 WHERE item_id=?", (item_id,))
            self.db.set("delivery_hold:" + item_id, None)

    def order(self, order_id):
        return self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))

    async def fetch_deal(self, order_id, *, fresh=False):
        read = getattr(self.market, "fresh_deal", self.market.deal) if fresh else self.market.deal
        return await resolve_binding(self, await read(order_id))

    @staticmethod
    def can_mark_sent(order):
        return bool(
            order
            and order["market_status"] == "PAID"
            and not order["problem"]
            and (
                order["stage"] in {"ignored", "historical", "delivered"}
                or order["module"] == CONFIRM_ONLY
                and order["stage"] == "new"
            )
        )

    async def debit_allowed(self, order_id):
        fresh = await self.fetch_deal(order_id, fresh=True)
        self.accept(fresh)
        binding = self.db.one("SELECT paused FROM bindings WHERE item_id=?", (fresh.item_id,))
        return (
            fresh.status == "PAID"
            and not fresh.problem
            and self.db.get("live_enabled")
            and not self.db.get("paused")
            and binding is not None
            and not binding["paused"]
        )

    async def purchase_binding(self, binding, price=None):
        if not automatic_limits(self.db, binding["item_id"]):
            return binding
        if price is None:
            price = binding.get("_auto_revenue")
        if price is None:
            item = await self.market.item(binding["item_id"])
            if not item or (item.get("user") or {}).get("id") != self.market.user_id:
                raise ServiceError("purchase_price_unavailable")
            try:
                price = rub(item.get("rawPrice", item.get("price")))
            except (ValueError, TypeError, ArithmeticError):
                raise ServiceError("purchase_price_unavailable") from None
        return apply_purchase_limits(self.db, binding, price)

    def update(self, order_id: str, **fields):
        allowed = {
            "stage",
            "module",
            "rental_uid",
            "rental_number",
            "expires_at",
            "cost",
            "error",
            "request_json",
            "idem_key",
            "target_order_id",
            "delivered_at",
        }
        if not fields.keys() <= allowed:
            raise ValueError("Unsupported order fields")
        self.db.execute(
            "UPDATE orders SET " + ",".join(f"{k}=?" for k in fields) + ",updated_at=? WHERE id=?",
            (*fields.values(), now(), order_id),
        )

        from .order_progress import record

        record(self.db, self.order(order_id))

    def accept(self, deal: Deal, *, historical=False):
        if deal.buyer_inputs:
            self.db.set(
                "buyer_inputs:" + deal.id, self.db.encrypt(json.dumps(deal.buyer_inputs, ensure_ascii=False))
            )
        elif self.db.get("buyer_inputs:" + deal.id):
            self.db.set("buyer_inputs:" + deal.id, None)
        old = self.order(deal.id)
        binding = self.db.one("SELECT * FROM bindings WHERE item_id=?", (deal.item_id,))
        module = lot_mode(binding) if binding else None
        old_review = self.db.get("order_review:" + deal.id)
        review_value = json.dumps(
            {"text": deal.review_text, "rating": deal.rating, "at": deal.review_at}, ensure_ascii=False
        )
        previous_review = self.db.decrypt(old_review) if old_review else None
        old_review_data = json.loads(previous_review) if previous_review else {}
        review_changed = deal.rating is not None and (
            old is None
            or old["rating"] != deal.rating
            or (deal.review_text is not None and old_review_data.get("text") != deal.review_text)
        )
        if deal.review_text is not None and previous_review != review_value:
            self.db.set("order_review:" + deal.id, self.db.encrypt(review_value))
        if old is None:
            cutoff = self.db.get("cutoff", now())
            # Importing history must not suppress an active paid order that arrived
            # after this store's first-start cutoff. The importer never calls process().
            stage = "historical" if deal.created_at < cutoff else "new"
            if not binding and stage == "new":
                stage = "ignored"
            self.db.execute(
                "INSERT INTO orders(id,item_id,buyer_id,buyer_name,chat_id,market_status,created_at,price,"
                "title,game,category,module,stage,problem,rating,completed_at,historical,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    deal.id,
                    deal.item_id,
                    deal.buyer_id,
                    deal.buyer_name,
                    deal.chat_id,
                    deal.status,
                    deal.created_at,
                    deal.price,
                    deal.title,
                    deal.game,
                    deal.category,
                    module,
                    stage,
                    deal.problem,
                    deal.rating,
                    deal.completed_at,
                    int(stage == "historical"),
                    now(),
                ),
            )
            if stage in {"new", "ignored"}:
                self.db.notify(
                    f"Новый заказ {deal.id}\n{deal.title}\n{money(deal.price)}",
                    f"order:{deal.id}",
                    deal.id,
                    purpose=(
                        "card:order:confirmed"
                        if deal.status in CONFIRMED
                        else "card:order:sent"
                        if deal.status == "SENT"
                        else "card:order:new"
                    ),
                )
        else:
            self.db.execute(
                "UPDATE orders SET market_status=?,problem=?,rating=?,completed_at=?,updated_at=? WHERE id=?",
                (deal.status, deal.problem, deal.rating, deal.completed_at, now(), deal.id),
            )
            if not old["historical"]:
                for name, changed in (
                    ("problem", deal.problem and not old["problem"]),
                    ("review", deal.rating is not None and deal.rating != old["rating"]),
                    ("seller_confirmed", deal.status == "SENT" and old["market_status"] != "SENT"),
                    ("buyer_confirmed", deal.status in CONFIRMED and old["market_status"] not in CONFIRMED),
                ):
                    if changed:
                        self.event_text(name, self.order(deal.id), f"{name}:{deal.rating or deal.status}")
                if deal.problem and not old["problem"]:
                    self.db.notify(f"Проблема по заказу {deal.id}", f"problem:{deal.id}")
                if deal.status in CONFIRMED and old["market_status"] not in CONFIRMED:
                    if old["module"] != CONFIRM_ONLY:
                        self.schedule(deal.id, "review_reminder", now() + 3600)
                    self.db.notify(
                        "Покупатель подтвердил получение.",
                        "order-confirmed:" + deal.id,
                        deal.id,
                        purpose="card:order:confirmed",
                    )
                if deal.status == "SENT" and old["market_status"] != "SENT":
                    self.db.notify(
                        "Заказ отмечен выполненным."
                        if old["module"] == CONFIRM_ONLY
                        else "Товар отправлен покупателю.",
                        "order-sent:" + deal.id,
                        deal.id,
                        purpose="card:order:sent",
                    )
            if (
                old["stage"] == "ignored"
                and (old["item_id"] == deal.item_id or old["item_id"] == deal.snapshot_item_id)
                and binding
                and not binding["paused"]
                and not old["historical"]
                and not historical
                and deal.status == "PAID"
                and not deal.problem
                and not self.db.get("manual_mark:" + deal.id)
                and self.untouched_order(old)
            ):
                self.db.execute("UPDATE orders SET item_id=? WHERE id=?", (deal.item_id, deal.id))
                self.update(deal.id, stage="new", module=module, error=None)
                self.db.audit("ignored_paid_order_resumed", deal.id)
        if review_changed and not self.order(deal.id)["historical"]:
            fingerprint = hashlib.sha256(review_value.encode()).hexdigest()[:20]
            self.db.notify(
                "Покупатель оставил отзыв.",
                "order-review:" + deal.id + ":" + fingerprint,
                deal.id,
                purpose="card:order:review",
            )
        if deal.status == "ROLLED_BACK":
            with self.db.transaction():
                self.db.execute(
                    "UPDATE stock SET state='free',order_id=NULL WHERE order_id=? AND state='reserved' "
                    "AND NOT EXISTS (SELECT 1 FROM outbox WHERE order_id=? AND purpose='delivery' "
                    "AND (attempts>0 OR state NOT IN ('pending','cancelled')))",
                    (deal.id, deal.id),
                )
                self.db.execute(
                    "UPDATE outbox SET state='cancelled' WHERE order_id=? AND purpose='delivery' AND state='pending'",
                    (deal.id,),
                )
            self.db.execute(
                "UPDATE jobs SET state='cancelled' WHERE order_id=? AND state='pending'", (deal.id,)
            )
            self.db.execute(
                "UPDATE outbox SET state='cancelled' WHERE order_id=? AND state='pending' "
                "AND NOT (channel='telegram' AND purpose='card:order:refund')",
                (deal.id,),
            )
            if old and not old["historical"] and old["market_status"] != "ROLLED_BACK":
                self.db.notify(
                    f"Возврат средств по заказу {deal.id}",
                    "refund:" + deal.id,
                    deal.id,
                    purpose="card:order:refund",
                )
            if self.order(deal.id)["stage"] not in {"delivered", "historical"}:
                self.update(deal.id, stage="cancelled")
        if deal.problem:
            self.db.execute(
                "UPDATE jobs SET state='cancelled' WHERE order_id=? AND state='pending'", (deal.id,)
            )
        order = self.order(deal.id)
        if (
            order["module"] == CONFIRM_ONLY
            and order["stage"] == "new"
            and deal.status in {"SENT", *CONFIRMED}
        ):
            self.update(deal.id, stage="marked_sent")
        from .order_progress import record

        record(self.db, self.order(deal.id))
        return self.order(deal.id)

    def untouched_order(self, row):
        """Only an unpaid-to-provider, unexposed order may re-enter automation."""
        if row["module"] is not None or any(
            row.get(k) is not None
            for k in (
                "cost",
                "rental_uid",
                "rental_number",
                "delivered_at",
                "request_json",
                "idem_key",
                "target_order_id",
            )
        ):
            return False
        for table, column in [
            ("provider_orders", "order_id"),
            ("stock", "order_id"),
            ("own_leases", "order_id"),
            ("own_extensions", "order_id"),
            ("expenses", "order_id"),
        ]:
            if self.db.one(f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1", (row["id"],)):
                return False
        return not self.db.one(
            "SELECT 1 FROM outbox WHERE order_id=? AND channel='playerok' LIMIT 1", (row["id"],)
        )

    def event_text(self, name: str, order: dict, suffix: str):
        if order["module"] != CONFIRM_ONLY and self.db.feature(name, order["item_id"]):
            self.db.enqueue(
                "playerok",
                order["chat_id"],
                self.render(name, order),
                f"event:{order['id']}:{suffix}",
                order_id=order["id"],
                purpose="event:" + name,
            )

    def render(self, name: str, order: dict | None = None, item_id=None) -> str:
        row = order or {}
        item_id = item_id or row.get("item_id")
        overrides = self.db.get("override:" + (item_id or ""), {})
        template = overrides.get("templates", {}).get(name, self.db.get("templates").get(name, ""))
        values = {
            "buyer": row.get("buyer_name", ""),
            "order": row.get("id", ""),
            "title": row.get("title", ""),
            "expires": self.expiry(row.get("expires_at")),
        }
        # Only documented substitutions; format() attribute/index access is not accepted.
        for key, value in values.items():
            template = template.replace("{" + key + "}", str(value))
        return template[:3800]

    def expiry(self, value):
        return datetime.fromtimestamp(value, self.tz).strftime("%d.%m.%Y %H:%M %Z") if value else "уточняется"

    def schedule(self, order_id: str, kind: str, due: float):
        self.db.execute(
            "INSERT OR IGNORE INTO jobs(id,kind,order_id,due_at) VALUES (?,?,?,?)",
            (f"{order_id}:{kind}", kind, order_id, due),
        )

    def fail(self, order_id: str, code: str, *, review=False):
        self.update(order_id, stage="review" if review else "failed", error=code)
        self.db.notify(
            f"⏸ Обработка заказа приостановлена\n\n🧾 Заказ: {order_id}\n{issue_text(code)}",
            f"failure:{order_id}:{code}",
            order_id,
        )

    async def process(self, order_id: str):
        lock = self._lock(order_id)
        async with lock:
            row = self.order(order_id)
            if (
                not row
                or row["stage"] in TERMINAL
                or row["stage"] in {"sending", "wait_selection"}
                or self.db.get("retry:" + order_id, 0) > now()
            ):
                return
            if self.db.get("paused") or not self.db.get("live_enabled", False):
                return
            if row["stage"] == "new" and recovery_item(self.db, row["item_id"]):
                return
            if row["stage"] == "extending":
                self.fail(order_id, "extension_interrupted_check_provider", review=True)
                return
            if row["stage"] == "creating_delivery":
                # Queuing the encrypted delivery and the stage transition are atomic.
                self.fail(order_id, "unexpected_delivery_stage", review=True)
                return
            try:
                fresh = await self.fetch_deal(order_id)
                self.accept(fresh)
                row = self.order(order_id)
                if row["stage"] in TERMINAL or fresh.problem or fresh.status == "ROLLED_BACK":
                    return
                if row["stage"] == "new" and fresh.status != "PAID":
                    return
                self.refresh_delivery_hold(row["item_id"])
                binding = self.db.one("SELECT * FROM bindings WHERE item_id=?", (row["item_id"],))
                if not binding:
                    self.fail(order_id, "binding_missing")
                    return
                if row["module"] == CONFIRM_ONLY:
                    if not binding["paused"] and not self.db.get("refund_pending:" + order_id):
                        self.schedule(order_id, "mark_sent", now())
                        self.db.execute(
                            "UPDATE jobs SET state='pending',due_at=? WHERE id=? AND state='cancelled'",
                            (now(), f"{order_id}:mark_sent"),
                        )
                    return
                if row["module"] in {"kosell", "extend", "littlefox"}:
                    binding = await self.purchase_binding(binding, min(row["price"], fresh.price))
                if binding["paused"] and row["stage"] == "new":
                    self.fail(order_id, "listing_paused")
                    return
                if row["stage"] == "new" and row["module"] in {"kosell", "extend"}:
                    supplier = (self.db.get("connection_snapshot") or {}).get("services", {}).get("kosell")
                    if not getattr(self.kosell, "configured", True) or (
                        supplier is not None and not supplier["ok"]
                    ):
                        # Wait for automatic reconnection, without failing the
                        # paid order or blocking stock deliveries in other lots.
                        self.db.set("retry:" + order_id, now() + 15)
                        return
                if row["stage"] == "new" and row["module"] == "littlefox":
                    supplier = (self.db.get("connection_snapshot") or {}).get("services", {}).get("littlefox")
                    if not getattr(self.littlefox, "configured", False) or (
                        supplier is not None and not supplier["ok"]
                    ):
                        self.db.set("retry:" + order_id, now() + 15)
                        return
                if row["module"] in MODES:
                    await self.external.process(row, self.external.binding(row["item_id"]))
                    return
                if row["module"] == "littlefox":
                    if row["stage"] == "new":
                        await self.prepare_littlefox(row, binding)
                        row = self.order(order_id)
                        if not row or row["stage"] in TERMINAL or row["market_status"] == "ROLLED_BACK":
                            return
                    if row["stage"] == "lf_pending":
                        await self.purchase_littlefox(row, binding)
                        row = self.order(order_id)
                        if not row or row["stage"] in TERMINAL or row["market_status"] == "ROLLED_BACK":
                            return
                    if row["stage"] == "lf_polling":
                        await self.poll_littlefox(row, binding)
                    return
                if row["stage"] == "new":
                    if row["module"] == "own_rent":
                        Rentals(self).deliver(row, binding)
                        return
                    if row["module"] == "stock":
                        self.stock_delivery(row, binding)
                        return
                    if row["module"] in {"extend", "own_extend"}:
                        selection = self.db.one(
                            "SELECT * FROM selections WHERE buyer_id=? AND expires_at>?",
                            (row["buyer_id"], now()),
                        )
                        if not selection:
                            self.update(order_id, stage="wait_selection")
                            self.db.enqueue(
                                "playerok",
                                row["chat_id"],
                                f"Продление оплачено. Выберите аренду: !продлить <номер>. Заказ {order_id}",
                                f"select:{order_id}",
                            )
                            return
                        target = self.owned_rental(row["buyer_id"], selection["order_id"])
                        if not target or target["expires_at"] <= now():
                            self.update(order_id, stage="wait_selection")
                            return
                        if (
                            row["module"] == "own_extend"
                            and (target["module"] != "own_rent" or target["item_id"] != binding["pool_item"])
                        ) or (
                            row["module"] == "extend"
                            and (
                                target["module"] != "kosell" or target["product_id"] != binding["product_id"]
                            )
                        ):
                            self.update(order_id, stage="wait_selection")
                            return
                        with self.db.transaction():
                            self.update(order_id, target_order_id=target["id"], stage="extension_ready")
                            self.db.execute("DELETE FROM selections WHERE buyer_id=?", (row["buyer_id"],))
                        row = self.order(order_id)
                    else:
                        await self.prepare_rent(row, binding)
                        row = self.order(order_id)
                        if not row or row["stage"] in TERMINAL or row["market_status"] == "ROLLED_BACK":
                            return
                if row["stage"] == "rent_pending":
                    await self.purchase(row)
                    row = self.order(order_id)
                    if not row or row["stage"] in TERMINAL or row["market_status"] == "ROLLED_BACK":
                        return
                if row["stage"] == "preparing":
                    await self.prepare_delivery(row, binding)
                elif row["stage"] == "extension_ready":
                    if row["module"] == "own_extend":
                        Rentals(self).extend(row, binding)
                    else:
                        await self.extend(row, binding)
            except ServiceError as exc:
                row = self.order(order_id)
                if row["stage"] == "cancelled":
                    return
                if exc.retry_after:
                    self.db.set("retry:" + order_id, now() + exc.retry_after)
                    return
                if exc.ambiguous and row["stage"] in {"rent_pending", "lf_pending"}:
                    self.update(order_id, error=exc.code)  # same key and request on the next tick
                    return
                if not exc.ambiguous and (
                    exc.code == "provider_exchange_rate_required"
                    or "network" in exc.code
                    or exc.code.endswith(("_500", "_502", "_503", "_504"))
                ):
                    self.db.set("retry:" + order_id, now() + 30)
                    return
                if row["stage"] == "preparing" and (
                    exc.ambiguous or "network" in exc.code or "503" in exc.code
                ):
                    return
                self.fail(order_id, exc.code, review=exc.ambiguous)
            except (KeyError, ValueError, TypeError):
                self.fail(order_id, "provider_response_contract_changed", review=True)

    def stock_delivery(self, row, binding):
        stock = self.db.reserve_stock(row["id"], row["item_id"])
        if not stock:
            self.fail(row["id"], "stock_empty")
            return
        payload = self.db.decrypt(stock["ciphertext"])
        if not self.queue_delivery(row, payload, binding["instruction"], stock["cost"]):
            self.db.execute(
                "UPDATE stock SET state='free',order_id=NULL WHERE id=? AND order_id=? AND state='reserved'",
                (stock["id"], row["id"]),
            )
            return
        Alerts(self).stock(row["item_id"])

    async def prepare_rent(self, row, binding):
        binding = await self.purchase_binding(
            binding, min(row["price"], binding.get("_auto_revenue", row["price"]))
        )
        if not binding["product_id"] or binding["max_cost"] <= 0:
            raise ServiceError("configure_product_and_cost_limit")
        products = {p["id"]: p for p in await self.kosell.products()}
        product = products.get(binding["product_id"])
        if not product or product["available_accounts"] <= 0:
            raise ServiceError("no_accounts")
        if not product["min_hours"] <= binding["hours"] <= product["max_hours"]:
            raise ServiceError("invalid_rental_duration")
        quote = await self.kosell.quote(binding["product_id"], binding["hours"])
        cost = rub(quote["total_rub"])
        self.check_cost(cost, binding)
        balance = await self.kosell.balance()
        currency = wallet(self.db)
        if not affordable(balance, quote, currency):
            raise ServiceError("insufficient_" + currency.lower() + "_balance")
        binding = await self.purchase_binding(binding, binding.get("_auto_revenue", row["price"]))
        self.check_cost(cost, binding)
        request = {
            "body": {
                "product_id": binding["product_id"],
                "duration_hours": binding["hours"],
                "currency": currency,
                "verify_before_issue": True,
            },
            "quoted_cost": cost,
            "max_cost": binding["max_cost"],
            "rub_rate": str(rate(quote)) if currency == "USD" else None,
        }
        current = self.order(row["id"])
        if not current or current["market_status"] == "ROLLED_BACK" or current["stage"] == "cancelled":
            return
        self.update(
            row["id"],
            stage="rent_pending",
            request_json=json.dumps(request),
            idem_key="playerok:rent:" + row["id"],
        )

    async def prepare_littlefox(self, row, binding):
        qty = max(1, int(binding.get("quantity") or 1))
        product_id = binding.get("product_id")
        if not product_id or binding["max_cost"] <= 0:
            raise ServiceError("configure_product_and_cost_limit")
        product = await self.littlefox.product(int(product_id))
        if not product.get("available") or (
            not product.get("stock_unlimited") and int(product.get("stock") or 0) < qty
        ):
            raise ServiceError("littlefox_out_of_stock")
        total = total_kopeks(product, qty)
        self.check_cost(total, binding)
        me = await self.littlefox.me()
        if int(me.get("balance_kopeks") or 0) < total:
            raise ServiceError("littlefox_insufficient_balance")
        binding = await self.purchase_binding(binding, binding.get("_auto_revenue", row["price"]))
        self.check_cost(total, binding)
        current = self.order(row["id"])
        if not current or current["market_status"] == "ROLLED_BACK" or current["stage"] == "cancelled":
            return
        request = {
            "product_id": int(product_id),
            "quantity": qty,
            "max_total_kopeks": int(binding["max_cost"]),
            "quoted_cost": total,
        }
        self.update(
            row["id"],
            stage="lf_pending",
            request_json=json.dumps(request),
            idem_key="playerok:lf:" + row["id"],
        )

    async def purchase_littlefox(self, row, binding):
        request = json.loads(row["request_json"])
        async with self._lock("lf_product:" + str(request["product_id"])):
            async with self._purchase_lock:
                if not await self.debit_allowed(row["id"]):
                    latest = self.order(row["id"])
                    if (
                        latest
                        and latest["market_status"] == "ROLLED_BACK"
                        and latest["stage"] not in {"delivered", "historical", "cancelled"}
                    ):
                        self.update(row["id"], stage="cancelled")
                    return
                result = await self.littlefox.create_order(
                    request["product_id"],
                    request["quantity"],
                    request["max_total_kopeks"],
                    row["id"],
                    row["idem_key"],
                )
        self._apply_littlefox_result(row, binding, result, request["quoted_cost"])

    async def poll_littlefox(self, row, binding):
        if not row.get("rental_uid"):
            self.fail(row["id"], "littlefox_order_missing", review=True)
            return
        result = await self.littlefox.get_order(row["rental_uid"])
        request = json.loads(row["request_json"]) if row.get("request_json") else {}
        self._apply_littlefox_result(row, binding, result, request.get("quoted_cost", 0))

    def _apply_littlefox_result(self, row, binding, result, fallback_cost):
        remote_id = str(result.get("id") or "")
        if remote_id:
            self.update(row["id"], rental_uid=remote_id)
        status = str(result.get("status") or "")
        if status == "delivered":
            delivery_data = result.get("delivery_data")
            if not isinstance(delivery_data, str) or not delivery_data.strip():
                self.fail(row["id"], "littlefox_missing_delivery", review=True)
                return
            cost = int(result.get("charged_kopeks") or result.get("total_kopeks") or fallback_cost or 0)
            self.queue_delivery(row, delivery_data, binding["instruction"], cost)
            return
        if status in {"processing", "recovering"}:
            self.update(row["id"], stage="lf_polling", error=None)
            self.db.set("retry:" + row["id"], now() + 5)
            return
        if status in {"failed", "refunded"}:
            code = str(result.get("failure_code") or status)
            self.fail(row["id"], "littlefox_" + code)
            return
        self.fail(row["id"], "littlefox_unknown_status", review=True)

    @staticmethod
    def check_cost(cost, binding):
        if cost < 0 or cost > binding["max_cost"]:
            raise ServiceError("purchase_limit_exceeded")

    async def purchase(self, row):
        request = json.loads(row["request_json"])
        async with self._purchase_lock:
            if not await self.debit_allowed(row["id"]):
                latest = self.order(row["id"])
                if (
                    latest
                    and latest["market_status"] == "ROLLED_BACK"
                    and latest["stage"] not in {"delivered", "historical", "cancelled"}
                ):
                    self.update(row["id"], stage="cancelled")
                return
            result = await self.kosell.rent(request["body"], row["idem_key"])
        # Keep a returned provider ID even when financial/expiry fields need
        # review. No credentials are requested and no new key is generated.
        self.update(row["id"], rental_uid=result["rental_uid"], rental_number=result.get("rental_number"))
        try:
            if result.get("product_id") not in {None, request["body"]["product_id"]}:
                raise ValueError()
            expiry = timestamp(result["expires_at"])
            cost = rub(result["price_rub"]) if result.get("price_rub") is not None else None
            if request["body"].get("currency") == "USD":
                number(result["price_paid"])
        except (ValueError, KeyError, TypeError, ArithmeticError):
            self.fail(row["id"], "kosell_result_requires_review", review=True)
            return
        with self.db.transaction():
            currency = request["body"].get("currency", "RUB")
            if result.get("currency_used") not in {None, currency}:
                self.fail(row["id"], "kosell_wallet_mismatch", review=True)
                return
            if currency == "USD":
                cost = charge(self.db, row["id"], currency, result["price_paid"], request.get("rub_rate"))
            elif cost is not None:
                charge(self.db, row["id"], currency, result["price_rub"])
            self.update(
                row["id"],
                rental_uid=result["rental_uid"],
                rental_number=result.get("rental_number"),
                expires_at=expiry,
                cost=cost,
                stage="cancelled" if self.order(row["id"])["market_status"] == "ROLLED_BACK" else "preparing",
                error=None,
            )
            self.db.set("delivery_required:" + row["id"], bool(result.get("delivery")))
        binding = self.db.one("SELECT * FROM bindings WHERE item_id=?", (row["item_id"],))
        cap = request.get("max_cost")
        if cap is None and binding:
            cap = (await self.purchase_binding(binding, row["price"]))["max_cost"]
        if binding and cost is not None and cost > cap:
            self.db.set("delivery_hold:" + binding["item_id"], "limits")
            self.db.execute("UPDATE bindings SET paused=1 WHERE item_id=?", (binding["item_id"],))
            self.db.notify(
                f"KOSell изменил цену при закупке заказа {row['id']}: {money(cost)}. "
                "В API нет атомарного ограничения цены; проверьте лот.",
                f"price_changed:{row['id']}",
            )

    async def prepare_delivery(self, row, binding):
        if self.db.get("delivery_required:" + row["id"], True):
            delivery = await self.kosell.delivery(row["rental_uid"])
            if delivery["state"] == "failed":
                self.fail(row["id"], "preparation_failed_refunded=" + str(delivery["refunded"]), review=True)
                return
            if delivery["state"] != "ready":
                if timestamp(delivery["deadline"]) < now():
                    self.fail(row["id"], "preparation_deadline_exceeded", review=True)
                return
        creds = await self.kosell.credentials(row["rental_uid"])
        text = (
            f"Логин: {creds['steam_login']}\nПароль: {creds['steam_password']}\n"
            f"До: {self.expiry(row['expires_at'])}\n"
            f"Номер аренды: {row['rental_number'] or row['id']}\n"
            "Код входа: !код <номер>\nСрок: !срок <номер>\nПродление: !продлить <номер>"
        )
        self.queue_delivery(row, text, binding["instruction"], row["cost"])

    def queue_delivery(self, row, payload, instruction, cost):
        text = f"Заказ {row['id']}\n{payload}"
        if instruction:
            text += "\n\n" + instruction
        if len(text) > 3900:
            self.fail(row["id"], "delivery_text_too_long", review=True)
            return False
        with self.db.transaction():
            self.db.enqueue(
                "playerok",
                row["chat_id"],
                text,
                f"delivery:{row['id']}",
                order_id=row["id"],
                purpose="delivery",
            )
            self.update(row["id"], stage="sending", cost=cost)
        return True

    def owned_rental(self, buyer_id, reference):
        return self.db.one(
            "SELECT o.*,b.product_id FROM orders o LEFT JOIN bindings b ON b.item_id=o.item_id "
            "WHERE o.buyer_id=? AND (o.id=? OR o.rental_number=?) AND o.module IN ('kosell','own_rent') "
            "AND o.stage='delivered' AND o.market_status!='ROLLED_BACK' AND o.problem=0",
            (buyer_id, reference, reference),
        )

    async def extend(self, row, binding):
        binding = await self.purchase_binding(
            binding, min(row["price"], binding.get("_auto_revenue", row["price"]))
        )
        target = self.owned_rental(row["buyer_id"], row["target_order_id"])
        if not target or not target["expires_at"] or target["expires_at"] <= now():
            self.fail(row["id"], "rental_not_active")
            return
        if target["product_id"] != binding["product_id"]:
            self.fail(row["id"], "extension_product_mismatch")
            return
        lock = self._lock("rental:" + target["rental_uid"])
        async with lock:
            quote = await self.kosell.extension_quote(target["rental_uid"], binding["hours"])
            cost = rub(quote["total_rub"])
            self.check_cost(cost, binding)
            currency = wallet(self.db)
            if not affordable(await self.kosell.balance(), quote, currency):
                raise ServiceError("insufficient_" + currency.lower() + "_balance")
            binding = await self.purchase_binding(binding, binding.get("_auto_revenue", row["price"]))
            self.check_cost(cost, binding)
            if not await self.debit_allowed(row["id"]):
                return
            # A crash after this commit always requires manual reconciliation.
            request = {
                "uid": target["rental_uid"],
                "hours": binding["hours"],
                "currency": currency,
                "rub_rate": str(rate(quote)) if currency == "USD" else None,
                "previous_expiry": target["expires_at"],
                "quoted_cost": cost,
            }
            self.update(row["id"], stage="extending", request_json=json.dumps(request))
            idem_key = "playerok:extend:" + row["id"]
            try:
                result = (
                    await self.kosell.extend(
                        target["rental_uid"], binding["hours"], currency="USD", key=idem_key
                    )
                    if currency == "USD"
                    else await self.kosell.extend(target["rental_uid"], binding["hours"], key=idem_key)
                )
                if not result.get("success") or result.get("currency") != currency:
                    self.fail(row["id"], "extension_result_requires_review", review=True)
                    return
                expiry = timestamp(result["new_expires_at"])
                actual_cost = charge(
                    self.db, row["id"], currency, result["price_paid"], request.get("rub_rate")
                )
            except ServiceError as exc:
                if exc.retry_after and not exc.ambiguous:
                    self.update(row["id"], stage="extension_ready", error=exc.code)
                    self.db.set("retry:" + row["id"], now() + exc.retry_after)
                    return
                self.fail(row["id"], exc.code, review=exc.ambiguous)
                return
            with self.db.transaction():
                self.update(target["id"], expires_at=expiry)
                self.update(row["id"], rental_uid=target["rental_uid"], expires_at=expiry, cost=actual_cost)
                if self.order(row["id"])["market_status"] != "ROLLED_BACK":
                    self.queue_delivery_without_transaction(
                        row, f"Аренда продлена до {self.expiry(expiry)}.", actual_cost
                    )
            if actual_cost > binding["max_cost"]:
                self.db.set("delivery_hold:" + binding["item_id"], "limits")
                self.db.execute("UPDATE bindings SET paused=1 WHERE item_id=?", (binding["item_id"],))
                self.db.notify(
                    f"Продление {row['id']} стоило выше лимита. Лот поставлен на ручную паузу.",
                    "extension_cost_changed:" + row["id"],
                )

    def queue_delivery_without_transaction(self, row, text, cost):
        full = f"Заказ {row['id']}\n{text}"
        if len(full) > 3900:
            self.fail(row["id"], "delivery_text_too_long", review=True)
            return
        self.db.enqueue(
            "playerok",
            row["chat_id"],
            full,
            f"delivery:{row['id']}",
            order_id=row["id"],
            purpose="delivery",
        )
        self.update(row["id"], stage="sending", cost=cost)

    async def finish_delivery(self, order_id):
        row = self.order(order_id)
        if row["stage"] == "delivered":
            return
        with self.db.transaction():
            self.update(order_id, stage="delivered", delivered_at=row["delivered_at"] or now())
            self.db.execute("UPDATE stock SET state='used' WHERE order_id=?", (order_id,))
            Rentals(self).delivered(order_id)
            self.schedule(order_id, "confirm_reminder", now() + 3600)
        self.db.notify(
            f"Заказ {order_id} выдан\n{row['title']}",
            f"delivered:{order_id}",
            order_id,
            purpose="card:order:delivered",
        )
        if self.db.feature("auto_confirm", row["item_id"]):
            self.schedule(order_id, "mark_sent", now())

    async def flush(self, send_telegram):
        await self.flush_channel("telegram", send_telegram)
        await self.flush_channel("playerok", send_telegram)
        await self.flush_channel("telegram", send_telegram)

    async def send_manual_reply(self, outbox_id):
        if self.db.get("live_enabled"):
            row = self.db.one(
                "SELECT * FROM outbox WHERE id=? AND channel='playerok' AND purpose='manual_reply'",
                (outbox_id,),
            )
            if row:
                await self.send_outbox(row)

    async def flush_channel(self, channel, send_telegram):
        from .media import Media

        media = Media(self.db)
        if channel == "playerok":
            for order in self.db.all(
                "SELECT o.id FROM orders o JOIN outbox b ON b.order_id=o.id "
                "WHERE o.stage='sending' AND b.state='sent' AND b.purpose='delivery'"
            ):
                await self.finish_delivery(order["id"])
            for order in self.db.all(
                "SELECT o.id, b.error FROM orders o JOIN outbox b ON b.order_id=o.id "
                "WHERE o.stage='sending' AND b.state='failed' AND b.purpose='delivery' "
                "AND NOT EXISTS (SELECT 1 FROM outbox b2 WHERE b2.order_id=o.id AND b2.purpose='delivery' "
                "AND b2.state IN ('pending','sending','uncertain','sent'))"
            ):
                self.fail(order["id"], order["error"] or "delivery_failed", review=True)
            # Orphaned sends after restart are uncertain; never blindly replay.
            for row in self.db.all("SELECT * FROM outbox WHERE state='uncertain' AND channel='playerok'"):
                if not self.db.get("live_enabled", False):
                    continue
                if self.db.get("uncertain_next:" + str(row["id"]), 0) > now():
                    continue
                text = self.db.decrypt(row["ciphertext"])
                try:
                    history = await self.market.messages(row["target"], row["created_at"] - 2)
                except ServiceError:
                    continue
                found = next(
                    (
                        m
                        for m in history
                        if m.user_id == self.market.user_id
                        and media.matches(row, m, text)
                        and not (
                            row["purpose"] == "manual_reply"
                            and self.db.one(
                                "SELECT id FROM outbox WHERE channel='playerok' AND target=? AND remote_id=? AND id!=?",
                                (row["target"], m.id, row["id"]),
                            )
                        )
                    ),
                    None,
                )
                if found:
                    self.db.set("uncertain_next:" + str(row["id"]), None)
                    self.db.set("uncertain_tries:" + str(row["id"]), None)
                    self.db.execute(
                        "UPDATE outbox SET state='sent',remote_id=? WHERE id=?", (found.id, row["id"])
                    )
                    if row["purpose"] == "external_confirmation":
                        self.db.set("outbox_ack:" + str(row["id"]), now())
                    if row["purpose"].startswith("bonus:"):
                        Loyalty(self).sent(row["purpose"])
                    if row["purpose"] == "delivery":
                        await self.finish_delivery(row["order_id"])
                    if row["purpose"] == "manual_reply":
                        self.record_manual_reply(row, found.id, found.created_at)
                else:
                    tries = int(self.db.get("uncertain_tries:" + str(row["id"]), 0)) + 1
                    self.db.set("uncertain_tries:" + str(row["id"]), tries)
                    delay = min(300, 5 * (2 ** min(tries - 1, 6)))
                    self.db.set("uncertain_next:" + str(row["id"]), now() + delay)
        for row in self.db.all(
            "SELECT * FROM outbox WHERE channel=? AND state='pending' AND not_before<=? "
            "AND (? OR purpose='manual_reply') ORDER BY id LIMIT 40",
            (channel, now(), channel != "playerok" or not self.db.get("paused")),
        ):
            if channel == "telegram" and not self.db.is_admin(row["target"]):
                self.cancel_send(row)
                continue
            if row["expires_at"] is not None and row["expires_at"] <= now():
                self.db.execute("UPDATE outbox SET state='cancelled' WHERE id=?", (row["id"],))
                continue
            if row["channel"] == "playerok":
                if row["purpose"].startswith("bonus:") and not Loyalty(self).validate_send(row):
                    continue
                if not self.db.get("live_enabled", False) or (
                    self.db.get("paused") and row["purpose"] != "manual_reply"
                ):
                    continue
                if row["order_id"]:
                    order = self.order(row["order_id"])
                    try:
                        fresh = await self.fetch_deal(
                            row["order_id"], fresh=row["purpose"] in {"guard", "delivery"}
                        )
                    except (
                        ServiceError,
                        KeyError,
                        TypeError,
                        ValueError,
                        ArithmeticError,
                        AttributeError,
                    ) as exc:
                        self.db.execute(
                            "UPDATE outbox SET not_before=? WHERE id=? AND state='pending'",
                            (now() + max(30, getattr(exc, "retry_after", 0)), row["id"]),
                        )
                        continue
                    self.accept(fresh)
                    if row["purpose"] == "guard" and (
                        fresh.status not in {"PAID", "SENT", *CONFIRMED}
                        or fresh.problem
                        or fresh.buyer_id != order["buyer_id"]
                        or fresh.chat_id != row["target"]
                        or not order["expires_at"]
                        or order["expires_at"] <= now()
                    ):
                        self.cancel_send(row)
                        continue
                    if row["purpose"].startswith("bonus:") and not Loyalty(self).validate_send(row):
                        continue
                    if fresh.status == "ROLLED_BACK" or order["historical"]:
                        continue
                    if fresh.problem and row["purpose"] in {
                        "delivery",
                        "confirm_reminder",
                        "review_reminder",
                    }:
                        continue
                    if (row["purpose"] == "confirm_reminder" and fresh.status in CONFIRMED) or (
                        row["purpose"] == "review_reminder" and fresh.rating is not None
                    ):
                        self.db.execute("UPDATE outbox SET state='cancelled' WHERE id=?", (row["id"],))
                        continue
                if row["purpose"] == "delivery":
                    order = self.order(row["order_id"])
                    expiry = order["expires_at"] if order else None
                    if order and order["module"] == "own_rent":
                        lease = self.db.one(
                            "SELECT expires_at FROM own_leases WHERE order_id=?", (order["id"],)
                        )
                        if lease:
                            expiry = lease["expires_at"]
                    if expiry is not None and expiry <= now():
                        if order["module"] == "own_rent":
                            Rentals(self).tick()
                        else:
                            self.cancel_send(row)
                            self.fail(row["order_id"], "rental_expired_before_delivery", review=True)
                        continue
                if row["purpose"] in {"reply", "guard"}:
                    chat = self.db.one("SELECT * FROM chats WHERE id=?", (row["target"],))
                    if chat and chat["operator_paused"]:
                        self.db.execute("UPDATE outbox SET state='cancelled' WHERE id=?", (row["id"],))
                        continue
            if row["expires_at"] is not None and row["expires_at"] <= now():
                self.cancel_send(row)
                continue
            if channel == "playerok" and (
                not self.db.get("live_enabled")
                or (self.db.get("paused") and row["purpose"] != "manual_reply")
            ):
                continue
            await self.send_outbox(row, send_telegram=send_telegram)

    async def send_outbox(self, row, *, send_telegram=None):
        from .media import Media

        changed = self.db.execute(
            "UPDATE outbox SET state='sending',attempts=attempts+1 WHERE id=? AND state='pending' AND not_before<=?",
            (row["id"], now()),
        ).rowcount
        if not changed:
            return
        try:
            text = self.db.decrypt(row["ciphertext"])
            if row["purpose"].startswith("bonus:"):
                Loyalty(self).expose(row)
            remote_id = (
                await Media(self.db).send(self.market, row, text)
                if row["channel"] == "playerok"
                else await send_telegram(row["target"], text, row["order_id"], row["purpose"])
            )
        except ServiceError as exc:
            state = "uncertain" if exc.ambiguous else "failed"
            if exc.retry_after and not exc.ambiguous:
                state = "pending"
            self.db.execute(
                "UPDATE outbox SET state=?,error=?,not_before=? WHERE id=?",
                (state, exc.code, now() + exc.retry_after, row["id"]),
            )
            if row["channel"] == "playerok":
                self.db.notify(
                    f"✉️ Ответ о доставке не получен\n\nЧат: {row['target']}\nОткройте переписку перед повторной отправкой.",
                    f"send_error:{row['id']}",
                )
            return
        self.db.execute(
            "UPDATE outbox SET state='sent',remote_id=?,error=NULL WHERE id=?", (str(remote_id), row["id"])
        )
        if row["purpose"] == "external_confirmation":
            self.db.set("outbox_ack:" + str(row["id"]), now())
        if row["purpose"].startswith("bonus:"):
            Loyalty(self).sent(row["purpose"])
        if row["purpose"] == "manual_reply":
            self.record_manual_reply(row, str(remote_id), now())
        if row["purpose"] == "delivery":
            await self.finish_delivery(row["order_id"])

    def record_manual_reply(self, row, remote_id, sent_at):
        self.db.execute(
            "UPDATE chats SET last_seller_at=max(last_seller_at,?) WHERE id=?",
            (sent_at, row["target"]),
        )
        self.db.execute(
            "INSERT OR IGNORE INTO chat_messages(id,chat_id,sender,ciphertext,created_at,needs_reply) "
            "VALUES (?,?,'seller',?,?,0)",
            (remote_id, row["target"], row["ciphertext"], sent_at),
        )

    def cancel_send(self, row):
        self.db.execute("UPDATE outbox SET state='cancelled' WHERE id=? AND state='pending'", (row["id"],))

    async def run_mark_sent(self, job_id):
        job = self.db.one("SELECT order_id FROM jobs WHERE id=? AND kind='mark_sent'", (job_id,))
        if not job:
            return
        oid = job["order_id"]
        async with self._locks.setdefault(oid, asyncio.Lock()):
            job = self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
            manual = self.db.get("manual_mark:" + oid)
            if (
                job["state"] not in {"pending", "uncertain"}
                or job["due_at"] > now()
                or not self.db.get("live_enabled")
                or (self.db.get("paused") and not manual)
            ):
                return
            try:
                fresh = await self.fetch_deal(oid, fresh=True)
            except (ServiceError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError) as exc:
                self.db.execute(
                    "UPDATE jobs SET due_at=? WHERE id=?",
                    (now() + max(30, getattr(exc, "retry_after", 0)), job_id),
                )
                return
            if self.db.one("SELECT state FROM jobs WHERE id=?", (job_id,))["state"] != job["state"]:
                return
            self.accept(fresh)
            if fresh.status in {"SENT", *CONFIRMED}:
                self.db.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
                return
            if job["state"] == "uncertain" and fresh.status != "ROLLED_BACK":
                self.db.execute("UPDATE jobs SET due_at=? WHERE id=?", (now() + 60, job_id))
                return
            order = self.order(oid)
            confirm_only = order["module"] == CONFIRM_ONLY
            binding = (
                self.db.one("SELECT paused FROM bindings WHERE item_id=?", (order["item_id"],))
                if confirm_only
                else None
            )
            if (
                fresh.status != "PAID"
                or fresh.problem
                or self.db.get("refund_pending:" + oid)
                or (manual and not self.can_mark_sent(order))
                or (
                    not manual
                    and confirm_only
                    and (not binding or binding["paused"] or order["stage"] != "new")
                )
                or (not manual and not confirm_only and not self.db.feature("auto_confirm", order["item_id"]))
            ):
                self.db.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (job_id,))
                if manual:
                    self.db.set("manual_mark:" + oid, False)
                return
            if not self.db.get("live_enabled") or (self.db.get("paused") and not manual):
                return
            self.db.execute("UPDATE jobs SET state='executing' WHERE id=?", (job_id,))
            try:
                status = await self.market.mark_sent(oid)
            except ServiceError as exc:
                delay = exc.retry_after if not exc.ambiguous else 0
                self.db.execute(
                    "UPDATE jobs SET state=?,due_at=? WHERE id=?",
                    (
                        "pending" if delay else "uncertain" if exc.ambiguous else "failed",
                        now() + delay,
                        job_id,
                    ),
                )
                if not delay:
                    self.db.notify(f"Проверьте отметку выполнения заказа {oid}", f"mark:{oid}", oid)
                return
            self.db.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
            if status in {"SENT", *CONFIRMED} and self.order(oid)["market_status"] == "PAID":
                self.accept(replace(fresh, status=status))

    async def run_jobs(self):
        if not self.db.get("live_enabled", False):
            return
        for job in self.db.all(
            "SELECT * FROM jobs WHERE (state='pending' OR (kind='mark_sent' AND state='uncertain')) AND due_at<=?",
            (now(),),
        ):
            if job["kind"] == "mark_sent":
                await self.run_mark_sent(job["id"])
                continue
            if self.db.get("paused"):
                continue
            order = self.order(job["order_id"])
            kind = job["kind"]
            try:
                fresh = await self.fetch_deal(order["id"])
            except (ServiceError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError) as exc:
                self.db.execute(
                    "UPDATE jobs SET due_at=? WHERE id=?",
                    (now() + max(30, getattr(exc, "retry_after", 0)), job["id"]),
                )
                continue
            self.accept(fresh)
            order = self.order(order["id"])
            cancel = fresh.problem or fresh.status == "ROLLED_BACK"
            if kind == "confirm_reminder":
                cancel |= fresh.status in CONFIRMED or not order["delivered_at"]
            elif kind == "review_reminder":
                cancel |= fresh.rating is not None or fresh.status not in CONFIRMED
            if cancel or not self.db.feature(kind, order["item_id"]):
                self.db.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (job["id"],))
                continue
            self.db.enqueue(
                "playerok",
                order["chat_id"],
                self.render(kind, order),
                f"job:{job['id']}",
                order_id=order["id"],
                purpose=kind,
            )
            self.db.execute("UPDATE jobs SET state='done' WHERE id=?", (job["id"],))

    async def sync_order(self, order_id, *, historical=False):
        reason_key = "order_read_reason:" + order_id
        if self.db.get("order_read_retry:" + order_id, 0) > now():
            return self.db.get(reason_key, "retry_pending")
        try:
            self.accept(await self.fetch_deal(order_id), historical=historical)
        except (
            ServiceError,
            TimeoutError,
            KeyError,
            TypeError,
            ValueError,
            ArithmeticError,
            AttributeError,
        ) as exc:
            reason = playerok_read_issue(exc)
            self.db.set("order_read_retry:" + order_id, now() + max(30, getattr(exc, "retry_after", 0)))
            self.db.set(reason_key, reason)
            return reason
        self.db.execute(
            "DELETE FROM settings WHERE key IN (?,?)", (reason_key, "order_read_retry:" + order_id)
        )
        self.db.set("checked:" + order_id, now())

    async def poll_orders(self, *, historical=False):
        seen = set()
        errors = Counter()
        async for order_id in self.market.recent_deal_ids(
            None if historical else ["PAID", "PENDING", "SENT"]
        ):
            if order_id in seen:
                continue
            if reason := await self.sync_order(order_id, historical=historical):
                errors[reason] += 1
            seen.add(order_id)
        if historical:
            return
        # Confirmations and reviews can arrive after an order leaves the active list.
        for row in self.db.all(
            "SELECT * FROM orders WHERE historical=0 AND market_status!='ROLLED_BACK' "
            "AND (created_at>? OR stage NOT IN ('delivered','marked_sent','ignored','cancelled','failed','review'))",
            (now() - 7 * 86400,),
        ):
            delay = 15 if row["market_status"] in {"PAID", "PENDING", "SENT"} else 300
            if row["id"] not in seen and now() - self.db.get("checked:" + row["id"], 0) >= delay:
                if reason := await self.sync_order(row["id"]):
                    errors[reason] += 1
        for row in self.db.all(
            "SELECT id FROM orders WHERE historical=0 AND stage NOT IN "
            "('delivered','marked_sent','ignored','cancelled','failed','review','historical')"
        ):
            if self.db.get("order_read_retry:" + row["id"], 0) <= now():
                await self.process(row["id"])
        pending = sum(errors.values())
        checked_at = now()
        previous = self.db.get("order_sync_health", {})
        self.db.set(
            "order_sync_health",
            {
                "pending": pending,
                "reasons": dict(errors),
                "at": checked_at,
                "since": (previous.get("since") or checked_at) if pending else None,
            },
        )
        return pending

    def recover(self):
        self.external.recover()
        self.db.execute(
            "UPDATE outbox SET state='cancelled' WHERE channel='telegram' AND state='pending' "
            "AND purpose='message' AND dedup GLOB 'admin:*:order-read:*'"
        )
        for row in self.db.all(
            "SELECT id,ciphertext FROM outbox WHERE state='pending' AND order_id IS NULL "
            "AND purpose='reply' AND expires_at IS NOT NULL AND channel='playerok'"
        ):
            if self.db.decrypt(row["ciphertext"]).startswith("Steam Guard:"):
                self.cancel_send(row)
        for row in self.db.all(
            "SELECT o.id FROM orders o JOIN external_bindings b ON b.item_id=o.item_id "
            "WHERE o.module IN ('stars','smm') AND o.stage='failed' AND o.error='provider_exchange_rate_required' "
            "AND o.market_status='PAID' AND o.historical=0 AND o.problem=0 AND o.cost IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM provider_orders p WHERE p.order_id=o.id)"
        ):
            self.update(row["id"], stage="new", error=None)
        for row in self.db.all(
            "SELECT o.id FROM orders o JOIN own_leases l ON l.order_id=o.id WHERE o.stage='sending' "
            "AND o.market_status!='ROLLED_BACK' AND l.state IN ('reset','closed') "
            "AND EXISTS (SELECT 1 FROM outbox b WHERE b.order_id=o.id AND b.purpose='delivery' AND b.state='cancelled')"
        ):
            self.fail(row["id"], "rental_expired_before_delivery", review=True)
        self.db.execute("UPDATE outbox SET state='uncertain' WHERE state='sending'")
        for row in self.db.all(
            "SELECT o.id, b.error FROM orders o JOIN outbox b ON b.order_id=o.id "
            "WHERE o.stage='sending' AND b.state='failed' AND b.purpose='delivery' "
            "AND NOT EXISTS (SELECT 1 FROM outbox b2 WHERE b2.order_id=o.id AND b2.purpose='delivery' "
            "AND b2.state IN ('pending','sending','uncertain','sent'))"
        ):
            self.fail(row["id"], row["error"] or "delivery_failed", review=True)
        for row in self.db.all("SELECT id FROM orders WHERE stage='creating_delivery'"):
            self.fail(row["id"], "unexpected_delivery_stage", review=True)
        for row in self.db.all("SELECT id FROM orders WHERE stage='extending'"):
            self.fail(row["id"], "extension_interrupted_check_provider", review=True)
        for row in self.db.all("SELECT id,item_id FROM listing_actions WHERE state='executing'"):
            self.db.execute("UPDATE listing_actions SET state='uncertain' WHERE id=?", (row["id"],))
            self.db.notify(
                f"Проверьте платное действие лота {row['item_id']}", "listing_recover:" + row["id"]
            )
        for row in self.db.all("SELECT id,order_id FROM jobs WHERE state='executing'"):
            self.db.execute("UPDATE jobs SET state='uncertain' WHERE id=?", (row["id"],))
            self.db.notify(
                f"Проверьте отметку выполнения заказа {row['order_id']}", "job_recover:" + row["id"]
            )

    def diagnostic(self):
        return {
            "provider_pending": self.db.one(
                "SELECT count(*) n FROM provider_orders WHERE state IN ('ready','creating','processing')"
            )["n"],
            "provider_review": self.db.one(
                "SELECT count(*) n FROM provider_orders WHERE state IN ('review','partial')"
            )["n"],
            "orders": self.db.one("SELECT count(*) n FROM orders")["n"],
            "review": self.db.one("SELECT count(*) n FROM orders WHERE stage='review'")["n"],
            "attention_orders": self.db.one(
                "SELECT count(*) n FROM orders WHERE stage IN ('review','failed') OR problem=1"
            )["n"],
            "uncertain": self.db.one(
                "SELECT count(*) n FROM outbox WHERE channel='playerok' AND state='uncertain'"
            )["n"],
            "paused": self.db.get("paused"),
        }
