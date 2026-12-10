"""Read-only service checks and delivery previews. Never call delivery mutations here."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass, field

from .models import ServiceError, money, now, rub, timestamp
from .ui_texts import issue_text
from .wallets import affordable, balance_text, wallet

CONNECTION_TIMEOUT = 15


def recovery_item(db, item_id):
    pending = db.get("visibility_test_pending")
    return isinstance(pending, dict) and pending.get("item_id") == item_id


def needs_kosell(db):
    return (
        bool(db.get("kosell_token"))
        or db.get("setup_source") == "kosell"
        or bool(db.one("SELECT item_id FROM bindings WHERE module IN ('kosell','extend') LIMIT 1"))
    )


def needs_littlefox(db):
    return (
        bool(db.get("littlefox_token"))
        or db.get("setup_source") == "littlefox"
        or bool(db.one("SELECT item_id FROM bindings WHERE fulfillment='littlefox' LIMIT 1"))
    )


def binding_fingerprint(binding):
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


async def connection_snapshot(
    db, market, kosell, *, check_kosell=True, littlefox=None, check_littlefox=False
):
    result = {"issues": [], "services": {}, "at": now()}

    targets = [("playerok", market, "profile"), ("kosell", kosell, "balance")]
    if check_littlefox and littlefox is not None:
        targets.append(("littlefox", littlefox, "me"))

    for name, client, method in targets:
        if name == "kosell" and not check_kosell:
            continue
        configured = getattr(client, "configured", True)
        status = {"configured": configured, "ok": False}
        result["services"][name] = status
        if not configured:
            result["issues"].append(name + "_not_configured")
            continue
        try:
            async with asyncio.timeout(CONNECTION_TIMEOUT):
                value = await getattr(client, method)()
            if name == "playerok":
                if not value["id"]:
                    raise ValueError()
                expected = (db.get("profile") or {}).get("id")
                if expected and expected != value["id"]:
                    raise ServiceError("playerok_account_changed")
                result["profile"] = {k: value[k] for k in ("id", "username", "balance")}
            elif name == "littlefox":
                if int(value.get("balance_kopeks", -1)) < 0:
                    raise ValueError()
                result["littlefox_balance"] = {
                    "balance_kopeks": int(value["balance_kopeks"]),
                    "held_kopeks": int(value.get("held_kopeks") or 0),
                    "balance": str(value.get("balance") or "0.00"),
                    "held": str(value.get("held") or "0.00"),
                    "username": str(value.get("username") or ""),
                }
            else:
                balance_text(value)
                if rub(value["balance_rub"]) < 0:
                    raise ValueError()
                result["kosell_balance"] = {
                    "balance_rub": value["balance_rub"],
                    "balance_usd": value.get("balance_usd"),
                }
            status["ok"] = True
        except TimeoutError:
            result["issues"].append(name + "_timeout")
        except ServiceError as exc:
            result["issues"].append(exc.code)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            result["issues"].append(name + "_invalid_response")
    return result


def save_connections(db, snapshot):
    """Persist actual read results; never fabricate a visibility test proof."""
    if "profile" in snapshot:
        db.set("profile", snapshot["profile"])
        db.set("last_profile", now())
    if "kosell_balance" in snapshot:
        db.set("kosell_balance", snapshot["kosell_balance"])
    if "littlefox_balance" in snapshot:
        db.set("littlefox_balance", snapshot["littlefox_balance"])
    db.set("connection_snapshot", snapshot)
    services = snapshot["services"]
    market_ready = services.get("playerok", {}).get("ok") is True
    db.set("live_enabled", market_ready)
    labels = []
    for name, label in (("playerok", "Playerok"), ("kosell", "KOSell"), ("littlefox", "LittleFox")):
        status = services.get(name)
        if status:
            labels.append(
                label
                + (
                    ": подключён"
                    if status["ok"]
                    else ": нет связи"
                    if status["configured"]
                    else ": не добавлен"
                )
            )
    db.set("readiness_status", " · ".join(labels) or "Добавьте аккаунт Playerok")


def connected_service(db, name, value):
    """A credential validation already performed the connection check."""
    snapshot = db.get("connection_snapshot") or {"services": {}, "issues": []}
    if now() - snapshot.get("at", 0) >= 60:
        # A newly validated supplier cannot validate an old Playerok session.
        for status in snapshot["services"].values():
            status["ok"] = False
    if name != "playerok":
        snapshot.pop("profile", None)
    snapshot["services"][name] = {"configured": True, "ok": True}
    snapshot["at"] = now()
    snapshot["issues"] = []
    if name == "playerok":
        snapshot["profile"] = {k: value[k] for k in ("id", "username", "balance")}
    elif name == "littlefox":
        snapshot["littlefox_balance"] = {
            "balance_kopeks": int(value["balance_kopeks"]),
            "held_kopeks": int(value.get("held_kopeks") or 0),
            "balance": str(value.get("balance") or "0.00"),
            "held": str(value.get("held") or "0.00"),
            "username": str(value.get("username") or ""),
        }
    else:
        snapshot["kosell_balance"] = {k: value[k] for k in ("balance_rub", "balance_usd") if k in value}
    save_connections(db, snapshot)


@dataclass
class Preview:
    checked_at: float = field(default_factory=now)
    issues: list[str] = field(default_factory=list)
    observations: list[str] = field(default_factory=list)
    sample: str = ""
    binding: str = ""
    confirmation_only: bool = False

    def text(self, expiry):
        issues = [
            "⚠️ " + (issue_text(issue) if re.fullmatch(r"[a-z][a-z0-9_]+", issue) else issue)
            for issue in self.issues
        ]
        if self.confirmation_only:
            return "\n".join(
                [
                    "✅ Только подтверждение",
                    "🕒 Обновлено: " + expiry(self.checked_at),
                    *self.observations,
                    *issues,
                    "",
                    "После оплаты бот отметит заказ выполненным. Товар передаёт продавец.",
                ]
            )
        return "\n".join(
            [
                "👁 Предпросмотр выдачи",
                "🕒 Обновлено: " + expiry(self.checked_at),
                "Результат: " + ("⏸ выдача пока недоступна" if self.issues else "✅ готов к выдаче"),
                *self.observations,
                *issues,
                "\n💬 Сообщение покупателю (образец):",
                self.sample,
                "\nℹ️ Это предпросмотр. Закупки, резерв и отправка покупателю не выполнялись.",
            ]
        )


async def preview_delivery(engine, item_id, *, rental_id=None):
    db, market, kosell = engine.db, engine.market, engine.kosell
    result = Preview()
    binding = db.one("SELECT * FROM bindings WHERE item_id=?", (item_id,))
    if not binding:
        result.issues.append("Лот не привязан.")
        return result
    result.confirmation_only = bool(binding["confirm_only"])
    if recovery_item(db, item_id):
        result.issues.append("Этот лот ожидает восстановления продажи.")
    result.binding = binding_fingerprint(binding)
    result.observations.append("Лот: " + binding["title"][:150])
    if db.get("paused") or binding["paused"]:
        result.issues.append("Включена ручная пауза.")
    if not 1 <= binding["hours"] <= 8760:
        result.issues.append("Некорректная длительность.")
    try:
        snapshot = await connection_snapshot(
            db,
            market,
            kosell,
            check_kosell=not result.confirmation_only and binding["module"] != "stock",
            littlefox=engine.littlefox,
            check_littlefox=not result.confirmation_only and binding.get("fulfillment") == "littlefox",
        )
        result.issues.extend(snapshot["issues"])
        if snapshot["services"]["playerok"]["ok"]:
            item = await market.item(item_id)
            if (item.get("user") or {}).get("id") != market.user_id:
                result.issues.append("Лот не принадлежит подключённому магазину.")
            if item["status"] != "APPROVED":
                result.issues.append("Лот не находится в активном статусе APPROVED.")
            if not result.confirmation_only and (
                binding["module"] in {"kosell", "extend"} or binding.get("fulfillment") == "littlefox"
            ):
                binding = await engine.purchase_binding(binding, rub(item.get("rawPrice", item["price"])))
        if result.confirmation_only:
            return result
        if binding.get("fulfillment") == "littlefox":
            from .littlefox import total_kopeks

            qty = max(1, int(binding.get("quantity") or 1))
            payload = "[товар LittleFox — закупается при оплате заказа]"
            if not binding["product_id"]:
                result.issues.append("Выберите товар LittleFox.")
            elif snapshot["services"].get("littlefox", {}).get("ok"):
                product = await engine.littlefox.product(int(binding["product_id"]))
                cost = total_kopeks(product, qty)
                bal = snapshot["littlefox_balance"]["balance_kopeks"]
                result.observations += [
                    f"LittleFox: {product.get('name', binding['product_id'])} × {qty}",
                    "Закупка: " + money(cost) + " · Баланс: " + money(bal),
                ]
                if not product.get("available") or (
                    not product.get("stock_unlimited") and int(product.get("stock") or 0) < qty
                ):
                    result.issues.append("Товар LittleFox отсутствует или недостаточно остатка.")
                if binding["max_cost"] > 0 and cost > binding["max_cost"]:
                    result.issues.append("Стоимость у поставщика выше суммы продажи.")
                if bal < cost:
                    result.issues.append("Недостаточно средств на балансе LittleFox.")
        elif binding.get("fulfillment") in {"stars", "smm"}:
            external = engine.external.binding(item_id)
            result.binding = engine.external.fingerprint(
                external, engine.external.provider(external["provider_id"])
            )
            await engine.external.preview(external, readonly=True)
            result.observations.append(
                f"Внешняя услуга: {binding['fulfillment']}, количество {external['quantity']}."
            )
            result.observations.append("Получатель, точная цена и баланс проверяются перед закупкой.")
            payload = "[подтверждённый поставщиком результат выполнения внешнего заказа]"
        elif binding.get("fulfillment") == "own_rent":
            account = db.one(
                "SELECT cost FROM own_accounts WHERE item_id=? AND state='free' ORDER BY id LIMIT 1",
                (item_id,),
            )
            if not account:
                result.issues.append("Нет свободных аккаунтов собственного пула.")
            result.observations.append("Себестоимость выдачи: " + money(account["cost"] if account else None))
            payload = "[реквизиты собственного аккаунта — скрыты]\nАренда: " + str(binding["hours"]) + " ч."
        elif binding.get("fulfillment") == "own_extend":
            target = db.one(
                "SELECT o.id,l.expires_at,l.state FROM orders o JOIN own_leases l ON l.order_id=o.id "
                "WHERE o.id=? AND o.item_id=? AND o.module='own_rent' AND o.stage='delivered' "
                "AND o.market_status!='ROLLED_BACK' AND o.problem=0",
                (rental_id, binding["pool_item"]),
            )
            if not target or target["state"] != "active" or target["expires_at"] <= now():
                result.issues.append("Выберите действующую аренду собственного пула.")
            payload = "Аренда продлена до [новый срок]."
            result.observations.append("Продление собственного пула без закупки у поставщика.")
        elif binding["module"] == "stock":
            count = db.one("SELECT count(*) n FROM stock WHERE item_id=? AND state='free'", (item_id,))["n"]
            result.observations.append(f"Свободных позиций: {count}")
            if not count:
                result.issues.append("Склад пуст.")
            payload = "[позиция со склада — скрыта]"
        else:
            payload = "Логин: [логин]\nПароль: [пароль]\nДо: [срок]\nНомер аренды: [номер]"
            if not binding["product_id"] or binding["max_cost"] <= 0:
                result.issues.append("Выберите товар KOSell.")
            if snapshot["services"]["kosell"]["ok"]:
                products = {p["id"]: p for p in await kosell.products()}
                product = products.get(binding["product_id"])
                quote = None
                if not product:
                    result.issues.append("Товар KOSell не найден.")
                elif binding["module"] == "kosell":
                    if product["available_accounts"] <= 0:
                        result.issues.append("У поставщика нет свободных аккаунтов.")
                    if not product["min_hours"] <= binding["hours"] <= product["max_hours"]:
                        result.issues.append("Длительность вне диапазона KOSell.")
                    else:
                        quote = await kosell.quote(binding["product_id"], binding["hours"])
                else:
                    target = db.one(
                        "SELECT o.*,b.product_id FROM orders o JOIN bindings b ON b.item_id=o.item_id "
                        "WHERE o.id=? AND o.module='kosell' AND o.stage='delivered' "
                        "AND o.market_status!='ROLLED_BACK' AND o.problem=0",
                        (rental_id,),
                    )
                    if not target or not target["expires_at"] or target["expires_at"] <= now():
                        result.issues.append("Выберите действующую аренду этого магазина.")
                    elif target["product_id"] != binding["product_id"]:
                        result.issues.append("Игра аренды не соответствует лоту продления.")
                    else:
                        active = next(
                            (r for r in await kosell.active() if r["rental_uid"] == target["rental_uid"]),
                            None,
                        )
                        if not active or timestamp(active["expires_at"]) <= now():
                            result.issues.append("Активная аренда не подтверждена KOSell.")
                        else:
                            quote = await kosell.extension_quote(target["rental_uid"], binding["hours"])
                    payload = "Аренда продлена до [новый срок]."
                if quote is not None:
                    cost = rub(quote["total_rub"])
                    if cost < 0:
                        raise ValueError()
                    balance = snapshot["kosell_balance"]
                    result.observations += [
                        "Расчёт KOSell: " + money(cost),
                        "Кошельки: " + balance_text(balance),
                        "Оплата: " + wallet(db),
                    ]
                    if cost > binding["max_cost"]:
                        result.issues.append("Стоимость у поставщика выше суммы продажи.")
                    if not affordable(balance, quote, wallet(db)):
                        result.issues.append("Недостаточно средств KOSell в выбранном кошельке.")
        result.sample = "Заказ [номер заказа]\n" + payload
        if binding["instruction"]:
            result.sample += "\n\n" + binding["instruction"]
    except ServiceError as exc:
        result.issues.append("Нет актуальных данных: " + exc.code)
    except (KeyError, ValueError, TypeError, ArithmeticError):
        result.issues.append("Нет актуальных данных: изменился формат ответа сервиса.")
    return result
