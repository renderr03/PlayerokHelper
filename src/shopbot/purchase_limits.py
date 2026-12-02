"""Internal per-order spending caps; no administrator form is required.

Old positive ceiling columns remain for format-1 templates and rollback
compatibility. Automatic bindings use the paid order amount, never those values.
"""

from decimal import ROUND_DOWN, Decimal

from .models import ServiceError


def automatic(db, item_id):
    return db.get("auto_cost:" + item_id, db.get("automatic_purchase_limits", True)) is True


def budget(db, price):
    if type(price) is not int or not 0 < price <= 10**12:
        raise ServiceError("purchase_price_unavailable")
    try:
        fee = Decimal(str(db.get("fee_percent") or 0))
    except (ValueError, ArithmeticError):
        raise ServiceError("purchase_price_unavailable") from None
    if not fee.is_finite() or not 0 <= fee < 100:
        raise ServiceError("purchase_price_unavailable")
    result = int((Decimal(price) * (100 - fee) / 100).to_integral_value(rounding=ROUND_DOWN))
    if result <= 0:
        raise ServiceError("purchase_price_unavailable")
    return result


def apply(db, binding, price, exchange=None):
    if not automatic(db, binding["item_id"]):
        return binding
    result = {**binding, "max_cost": budget(db, price), "_auto_revenue": price}
    if exchange is not None:
        exchange = Decimal(str(exchange))
        if not exchange.is_finite() or exchange <= 0:
            raise ServiceError("provider_exchange_rate_required")
        result["max_native"] = str(
            (Decimal(result["max_cost"]) / 100 / exchange).quantize(
                Decimal("0.00000001"),
                rounding=ROUND_DOWN,
            )
        )
    return result
