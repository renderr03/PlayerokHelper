from __future__ import annotations

from decimal import ROUND_CEILING, Decimal

from .alerts import Alerts
from .littlefox import total_kopeks
from .models import money, now, rub


def _littlefox_product(db, product_id, lf_products):
    if product_id is None:
        return None
    if isinstance(lf_products, dict):
        return (
            lf_products.get(str(product_id)) or lf_products.get(int(product_id))
            if str(product_id).isdigit()
            else lf_products.get(str(product_id))
        )
    catalog = db.get("littlefox_catalog") or []
    for entry in catalog:
        if str(entry.get("id")) == str(product_id):
            return entry
    return None


def estimate(db, binding, item, quotes, lf_products=None):
    result = {"at": now(), "known": False}
    fee = db.get("fee_percent")
    cost = None
    mode = binding.get("fulfillment") or binding["module"]
    if mode in {"stars", "smm"}:
        quote = db.get("external_margin:" + binding["item_id"], {})
        cost = quote.get("cost") if now() - quote.get("at", 0) <= 300 else None
    elif mode == "kosell":
        quote = quotes.get((binding["product_id"], binding["hours"]))
        cost = rub(quote["total_rub"]) if quote else None
    elif mode == "littlefox":
        prod = _littlefox_product(db, binding.get("product_id"), lf_products)
        if prod is not None:
            cost = total_kopeks(prod, int(binding.get("quantity") or 1))
    elif mode in {"stock", "own_rent"}:
        table = "stock" if mode == "stock" else "own_accounts"
        row = db.one(
            f"SELECT cost FROM {table} WHERE item_id=? AND state='free' ORDER BY id LIMIT 1",
            (binding["item_id"],),
        )
        cost = row["cost"] if row else None
    elif mode == "own_extend":
        cost = 0
    if cost is not None and fee is not None:
        price = rub(item.get("rawPrice", item["price"]))
        fee_dec = Decimal(str(fee))
        commission = int(Decimal(price) * fee_dec / 100)
        margin = price - commission - cost
        margin_pct = round(margin * 100 / price, 1) if price > 0 else 0.0
        min_pct = Decimal(str(db.get("margin_alert_percent", 10) or 0))
        candidates = []
        if 100 - fee_dec - min_pct > 0:
            rec_pct = (
                int(
                    ((Decimal(cost) * 100 / (100 - fee_dec - min_pct)) / 100).to_integral_value(
                        rounding=ROUND_CEILING
                    )
                )
                * 100
            )
            candidates.append(rec_pct)
        if binding.get("margin_min") is not None and 100 - fee_dec > 0:
            rec_min = (
                int(
                    (
                        (Decimal(cost + int(binding["margin_min"])) * 100 / (100 - fee_dec)) / 100
                    ).to_integral_value(rounding=ROUND_CEILING)
                )
                * 100
            )
            candidates.append(rec_min)
        recommended_price = max(candidates) if candidates else None
        result.update(
            known=True,
            price=price,
            cost=cost,
            commission=commission,
            margin=margin,
            margin_pct=margin_pct,
            recommended_price=recommended_price,
        )
    return result


def record(engine, binding, item, quotes, lf_products=None):
    prev = engine.db.get("margin:" + binding["item_id"]) or {}
    try:
        result = estimate(engine.db, binding, item, quotes, lf_products=lf_products)
    except (KeyError, ValueError, TypeError, ArithmeticError):
        result = {"at": now(), "known": False}
    if prev.get("known") and prev.get("cost") is not None and result.get("known"):
        old_cost = int(prev["cost"])
        result["prev_cost"] = old_cost
        jumped = old_cost > 0 and (result["cost"] - old_cost) * 100 >= old_cost * 10
        rec_hint = (
            f" Рекомендуемая цена: от {money(result['recommended_price'])}."
            if result.get("recommended_price") and result["recommended_price"] > result["price"]
            else ""
        )
        Alerts(engine).observe(
            "cost_jump:" + binding["item_id"],
            jumped,
            f"📈 Закупка товара {binding['title']} выросла: {money(old_cost)} → {money(result['cost'])}. "
            f"Ожидаемый доход: {money(result['margin'])} ({result['margin_pct']}%).{rec_hint}",
            f"✅ Цена закупки лота {binding['item_id']} стабилизировалась.",
        )
    engine.db.set("margin:" + binding["item_id"], result)
    threshold = binding.get("margin_min")
    min_pct = engine.db.get("margin_alert_percent", 10)
    if result.get("known"):
        if threshold is not None:
            low = result["margin"] < threshold
        else:
            low = result["margin"] < 0 or (bool(min_pct) and result["margin_pct"] < float(min_pct))
        rec_hint = (
            f" Рекомендуемая цена: от {money(result['recommended_price'])}."
            if result.get("recommended_price") and result["recommended_price"] > result["price"]
            else ""
        )
        Alerts(engine).observe(
            "margin:" + binding["item_id"],
            low,
            f"📉 Ожидаемый доход товара {binding['title']}: {money(result['margin'])} ({result['margin_pct']}%). "
            f"{rec_hint} Расходы на продвижение учитываются отдельно; цены и закупки не изменены.",
            f"✅ Ожидаемая маржа лота {binding['item_id']} восстановилась.",
        )
