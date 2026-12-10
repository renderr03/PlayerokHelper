from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime

from .alerts import Alerts
from .checks import recovery_item
from .engine import Engine
from .listing_policy import EXTERNAL_MODES, auto_hide_external, safe_reason
from .littlefox import total_kopeks
from .margins import record
from .models import ServiceError, money, now, rub
from .wallets import number, wallet


class Listings:
    def __init__(self, engine: Engine):
        self.engine, self.db = engine, engine.db
        self.lock = asyncio.Lock()

    def notify(self, binding, item, action, dedup, *, reason=None, error=None):
        item = item or {}
        buyer = item.get("buyer") or {}
        self.db.notify(
            json.dumps(
                {
                    "item_id": binding["item_id"],
                    "title": item.get("name") or binding["title"],
                    "slug": item.get("slug"),
                    "price": item.get("price"),
                    "status": item.get("status"),
                    "buyer_id": buyer.get("id"),
                    "buyer_name": buyer.get("username"),
                    "action": action,
                    "reason": reason,
                    "error": error.code if error else None,
                    "ambiguous": error.ambiguous if error else False,
                },
                ensure_ascii=False,
            ),
            dedup,
            purpose="card:listing",
        )

    async def availability(
        self, binding, products, balance, quotes=None, *, lf_products=None, lf_balance=None
    ):
        self.engine.refresh_delivery_hold(binding["item_id"])
        paused = self.db.one("SELECT paused FROM bindings WHERE item_id=?", (binding["item_id"],))
        if paused:
            binding = {**binding, "paused": paused["paused"]}
        if binding.get("confirm_only"):
            return "manual_pause" if self.db.get("paused") or binding["paused"] else None
        if binding["module"] in {"kosell", "extend"} or binding.get("fulfillment") == "littlefox":
            binding = await self.engine.purchase_binding(binding)
        if self.db.get("paused") or binding["paused"]:
            return "manual_pause"
        if binding.get("fulfillment") == "littlefox":
            if lf_products is None or lf_balance is None:
                return "littlefox_unavailable"
            product = lf_products.get(binding["product_id"])
            if not product:
                return "littlefox_product_missing"
            qty = max(1, int(binding.get("quantity") or 1))
            if not product.get("available") or (
                not product.get("stock_unlimited") and int(product.get("stock") or 0) < qty
            ):
                return "littlefox_out_of_stock"
            if binding["max_cost"] <= 0:
                return "cost_limit_not_configured"
            cost = total_kopeks(product, qty)
            if cost > binding["max_cost"]:
                return "purchase_limit_exceeded"
            if lf_balance < cost:
                return "littlefox_insufficient_balance"
            return None
        if binding.get("fulfillment") in EXTERNAL_MODES:
            try:
                await self.engine.external.preview(self.engine.external.binding(binding["item_id"]))
                return None
            except ServiceError as error:
                return safe_reason(error.code)
            except (ValueError, KeyError, TypeError, ArithmeticError):
                return "external_provider_invalid_response"
        if binding.get("fulfillment") == "own_rent":
            count = self.db.one(
                "SELECT count(*) n FROM own_accounts WHERE item_id=? AND state='free'", (binding["item_id"],)
            )["n"]
            return "own_pool_empty" if count == 0 else None
        if binding.get("fulfillment") == "own_extend":
            return None if binding.get("pool_item") else "own_pool_not_configured"
        if binding["module"] == "stock":
            count = self.db.one(
                "SELECT count(*) n FROM stock WHERE item_id=? AND state='free'", (binding["item_id"],)
            )["n"]
            return "stock_empty" if not count else None
        if products is None or balance is None:
            return "kosell_unavailable"
        product = products.get(binding["product_id"])
        if not product:
            return "product_missing"
        if binding["max_cost"] <= 0:
            return "cost_limit_not_configured"
        if binding["module"] == "kosell" and product["available_accounts"] <= 0:
            return "no_accounts"
        if binding["module"] == "kosell":
            if not product["min_hours"] <= binding["hours"] <= product["max_hours"]:
                return "invalid_duration"
            quotes = {} if quotes is None else quotes
            key = (binding["product_id"], binding["hours"])
            if key not in quotes:
                # Cache failures too: other lots and alerts must not retry the same
                # failed quote again during this cycle.
                quotes[key] = None
                quotes[key] = await self.engine.kosell.quote(*key)
            if quotes[key] is None:
                raise ServiceError("quote_unavailable")
            cost = rub(quotes[key]["total_rub"])
        else:
            # Exact extension price depends on the chosen existing rental. Check it
            # again before debit; hourly price is only the availability estimate.
            cost = rub(product["price_per_hour_rub"]) * binding["hours"]
        if cost > binding["max_cost"]:
            return "purchase_limit_exceeded"
        currency = wallet(self.db)
        native_cost = cost
        if currency == "USD":
            if binding["module"] == "kosell":
                native_cost = number(quotes[(binding["product_id"], binding["hours"])]["total_usd"])
            else:
                native_cost = number(product["price_per_hour_usd"]) * binding["hours"]
        if balance < native_cost:
            return "insufficient_" + currency.lower() + "_balance"
        return None

    async def tick(self, *, snapshot=None):
        async with self.lock:
            rows = self.db.all("SELECT * FROM bindings")
            products = balance = None
            quotes = {}
            if any(not b["confirm_only"] and b["module"] != "stock" for b in rows):
                try:
                    products = {p["id"]: p for p in await self.engine.kosell.products()}
                    if snapshot is None:
                        wallets = await self.engine.kosell.balance()
                        balance = (
                            number(wallets["balance_usd"])
                            if wallet(self.db) == "USD"
                            else rub(wallets["balance_rub"])
                        )
                    elif snapshot.get("services", {}).get("kosell", {}).get("ok"):
                        wallets = snapshot["kosell_balance"]
                        balance = (
                            number(wallets["balance_usd"])
                            if wallet(self.db) == "USD"
                            else rub(wallets["balance_rub"])
                        )
                except (ServiceError, KeyError, ValueError, TypeError, ArithmeticError):
                    balance = None
                    self.db.notify(
                        "KOSell недоступен: скрываем связанные лоты.", f"kosell_outage:{int(now() // 3600)}"
                    )
            lf_products = lf_balance = None
            if any(not b["confirm_only"] and b.get("fulfillment") == "littlefox" for b in rows):
                try:
                    if getattr(self.engine.littlefox, "configured", False):
                        lf_list = await self.engine.littlefox.all_products()
                        lf_products = {int(p["id"]): p for p in lf_list}
                        lf_me = await self.engine.littlefox.me()
                        lf_balance = int(lf_me.get("balance_kopeks") or 0)
                        self.db.set(
                            "littlefox_catalog",
                            [
                                {
                                    "id": int(p["id"]),
                                    "name": str(p.get("name") or ""),
                                    "price_kopeks": int(p["price_kopeks"]),
                                    "stock": p.get("stock"),
                                    "stock_unlimited": bool(p.get("stock_unlimited")),
                                    "available": bool(p.get("available")),
                                    "wholesale_tiers": p.get("wholesale_tiers") or [],
                                }
                                for p in lf_list[:500]
                            ],
                        )
                except (ServiceError, KeyError, ValueError, TypeError, ArithmeticError):
                    lf_products = lf_balance = None
            for binding in rows:
                if recovery_item(self.db, binding["item_id"]):
                    continue
                try:
                    reason = await self.availability(
                        binding, products, balance, quotes, lf_products=lf_products, lf_balance=lf_balance
                    )
                except (ServiceError, KeyError, ValueError, TypeError, ArithmeticError):
                    reason = "quote_unavailable"
                item_id = binding["item_id"]
                external = not binding["confirm_only"] and binding.get("fulfillment") in EXTERNAL_MODES
                auto_hide = auto_hide_external(self.db, item_id)
                may_hide = not external or auto_hide or self.db.get("paused")
                global_hide = self.db.get("global_hide:" + item_id, False)
                may_restore = not external or auto_hide or global_hide
                if not may_hide and not may_restore and not (binding["auto_restore"] or binding["auto_bump"]):
                    self.db.execute(
                        "UPDATE bindings SET healthy_count=?,hide_reason=? WHERE item_id=?",
                        (0 if reason else binding["healthy_count"] + 1, reason, item_id),
                    )
                    continue
                item, operation = None, "read"
                try:
                    candidate = await self.engine.market.item(item_id)
                    if not candidate or (candidate.get("user") or {}).get("id") != self.engine.market.user_id:
                        raise ServiceError("listing_unavailable")
                    item = candidate
                    current = self.db.one("SELECT confirm_only FROM bindings WHERE item_id=?", (item_id,))
                    if not current or current["confirm_only"] != binding["confirm_only"]:
                        continue
                    if not binding["confirm_only"]:
                        record(self.engine, binding, item, quotes, lf_products=lf_products)
                    intent = self.db.get("visibility_intent:" + item_id)
                    if (
                        intent == "hide"
                        and item["status"] in self.engine.market.visibility["hide"]["hidden_statuses"]
                    ):
                        self.db.execute("UPDATE bindings SET hidden_by_bot=1 WHERE item_id=?", (item_id,))
                        binding["hidden_by_bot"] = 1
                        self.db.set("visibility_intent:" + item_id, None)
                    if binding["hidden_by_bot"] and item["status"] == "APPROVED":
                        # A restore may have completed just before a crash; do not repeat it.
                        self.db.execute("UPDATE bindings SET hidden_by_bot=0 WHERE item_id=?", (item_id,))
                        binding["hidden_by_bot"] = 0
                        self.db.set("global_hide:" + item_id, False)
                    if reason:
                        self.db.execute(
                            "UPDATE bindings SET healthy_count=0,hide_reason=? WHERE item_id=?",
                            (reason, item_id),
                        )
                        if not may_hide:
                            continue
                        if item["status"] == "APPROVED":
                            # Commit intent before remote mutation. A crash is reconciled
                            # against item state on the next pass, without republishing.
                            self.db.set("visibility_intent:" + item_id, "hide")
                            hide_event = {"reason": reason, "at": now(), "confirmed": False}
                            self.db.set("last_auto_hide:" + item_id, hide_event)
                            if external and self.db.get("paused"):
                                self.db.set("global_hide:" + item_id, True)
                            operation = "hide"
                            async with self.engine._lock("visibility:" + item_id):
                                await self.engine.market.set_visible(item_id, False)
                            self.db.set("last_auto_hide:" + item_id, {**hide_event, "confirmed": True})
                            self.db.execute("UPDATE bindings SET hidden_by_bot=1 WHERE item_id=?", (item_id,))
                            self.db.set("visibility_intent:" + item_id, None)
                            self.notify(
                                binding,
                                item,
                                operation,
                                f"hide:{item_id}:{reason}",
                                reason=reason,
                            )
                        elif self.db.get("visibility_intent:" + item_id) == "hide":
                            hidden = self.engine.market.visibility["hide"]["hidden_statuses"]
                            if item["status"] in hidden:
                                self.db.execute(
                                    "UPDATE bindings SET hidden_by_bot=1 WHERE item_id=?", (item_id,)
                                )
                                self.db.set("visibility_intent:" + item_id, None)
                        continue
                    healthy = binding["healthy_count"] + 1
                    self.db.execute(
                        "UPDATE bindings SET healthy_count=?,hide_reason=NULL WHERE item_id=?",
                        (healthy, item_id),
                    )
                    if binding["hidden_by_bot"] and healthy >= 2 and may_restore:
                        operation = "restore"
                        async with self.engine._lock("visibility:" + item_id):
                            await self.engine.market.set_visible(item_id, True)
                        self.db.execute("UPDATE bindings SET hidden_by_bot=0 WHERE item_id=?", (item_id,))
                        self.db.set("global_hide:" + item_id, False)
                        self.notify(binding, item, operation, f"restore:{item_id}:{int(now())}")
                        continue
                    if self.db.get("paused") or (binding["hidden_by_bot"] and not may_restore):
                        continue
                    if binding["auto_restore"] and item["status"] in {"SOLD", "EXPIRED"}:
                        if now() - binding["last_listing_action"] >= 300:
                            operation = "publish"
                            await self.action(binding, item, operation)
                    elif binding["auto_bump"] and item["status"] == "APPROVED":
                        if now() - binding["last_bump"] >= binding["bump_interval"]:
                            if self.db.get("promo_peak_enabled"):
                                h = datetime.now(self.engine.tz).hour
                                start = int(self.db.get("promo_peak_start", 10))
                                end = int(self.db.get("promo_peak_end", 23))
                                in_peak = (start <= h < end) if start <= end else (h >= start or h < end)
                                if not in_peak:
                                    continue
                            operation = "bump"
                            await self.action(binding, item, operation)
                except ServiceError as exc:
                    self.notify(
                        binding,
                        item,
                        operation,
                        f"listing_error:{item_id}:{operation}:{exc.code}:{int(now() // 3600)}",
                        reason=reason if operation == "hide" else None,
                        error=exc,
                    )

            await Alerts(self.engine).availability(rows, products, balance, quotes)

    async def action(self, binding, item, kind):
        item_id = item["id"]
        if self.db.one(
            "SELECT id FROM listing_actions WHERE item_id=? AND state IN ('executing','uncertain')",
            (item_id,),
        ):
            return
        tiers = await self.engine.market.tiers(item)
        tiers = sorted((t for t in tiers if rub(t["price"]) >= 0), key=lambda t: rub(t["price"]))
        if not tiers:
            return
        tier = tiers[0]
        cost = rub(tier["price"])
        action_id = str(uuid.uuid4())
        day = datetime.now(self.engine.tz).date().isoformat()
        with self.db.transaction():
            if not self.db.one("SELECT item_id FROM bindings WHERE item_id=?", (item_id,)):
                return
            if cost:
                action_limit = self.db.get("action_limit")
                daily_budget = self.db.get("daily_budget")
                spent = self.db.one(
                    "SELECT coalesce(sum(amount),0) n FROM expenses "
                    "WHERE day=? AND kind!='bonus' AND state IN ('reserved','paid')",
                    (day,),
                )["n"]
                reason = None
                if not self.db.get("paid_enabled"):
                    reason = "Платные действия отключены."
                elif cost > action_limit:
                    reason = f"Превышен лимит одной операции ({money(action_limit)})."
                elif spent + cost > daily_budget:
                    if spent > 0:
                        rem = max(0, daily_budget - spent)
                        self.db.notify(
                            "✅ Суточный бюджет продвижения исчерпан\n\n"
                            f"Потрачено: {money(spent)} из {money(daily_budget)}. "
                            f"Остаток ({money(rem)}) меньше цены поднятия ({money(cost)}).",
                            f"budget_done:{day}",
                            purpose="listing_budget",
                        )
                        return
                    reason = f"Остаток суточного бюджета: {money(max(0, daily_budget - spent))}."
                if reason:
                    action = "поднятие" if kind == "bump" else "повторное выставление"
                    title = " ".join((binding["title"] or "").split())[:120] or item_id
                    self.db.notify(
                        f"🚀 Пропущено {action} лота\n\nЛот: {title}\nСтоимость: {money(cost)}\n{reason}",
                        f"budget:{day}:{item_id}:{kind}",
                        purpose="listing_budget",
                    )
                    return
            self.db.execute(
                "INSERT INTO expenses VALUES (?,?,?,?,?,?,?,?)",
                (action_id, None, item_id, kind, cost, "reserved", day, now()),
            )
            self.db.execute(
                "INSERT INTO listing_actions VALUES (?,?,?,?,?,?,?,?)",
                (action_id, item_id, kind, "executing", cost, tier["id"], now(), None),
            )
        try:
            result = await self.engine.market.listing_action(item_id, tier["id"], kind)
        except ServiceError as exc:
            state = "uncertain" if exc.ambiguous else "failed"
            self.db.execute(
                "UPDATE listing_actions SET state=?,error=? WHERE id=?", (state, exc.code, action_id)
            )
            if not exc.ambiguous:
                self.db.execute("UPDATE expenses SET state='released' WHERE id=?", (action_id,))
            raise
        actual = result.get("statusPayment")
        previous_payment = item.get("statusPayment") or {}
        actual_cost = (
            rub(actual["value"])
            if actual and actual.get("id") != previous_payment.get("id") and actual.get("value") is not None
            else cost
        )
        with self.db.transaction():
            self.db.execute("UPDATE expenses SET state='paid',amount=? WHERE id=?", (actual_cost, action_id))
            self.db.execute("UPDATE listing_actions SET state='done' WHERE id=?", (action_id,))
            self.db.execute(
                "UPDATE bindings SET last_listing_action=?,last_bump=CASE WHEN ?='bump' "
                "THEN ? ELSE last_bump END WHERE item_id=?",
                (now(), kind, now(), item_id),
            )
        if actual_cost > cost:
            self.db.set("paid_enabled", False)
            self.db.notify(
                "Playerok списал больше указанной цены. Платная автоматика отключена.",
                "unexpected_listing_price:" + action_id,
            )
