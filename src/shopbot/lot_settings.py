from .models import now

CONFIRM_ONLY = "confirm_only"


def mode(binding):
    if binding.get("confirm_only"):
        return CONFIRM_ONLY
    return binding.get("fulfillment") or binding["module"]


def remove_lot(db, item_id):
    """Detach automation while keeping inventory, orders and supplier history."""
    from .checks import recovery_item

    with db.transaction():
        if recovery_item(db, item_id) or db.get("visibility_intent:" + item_id):
            return "Дождитесь восстановления продажи в Playerok и повторите удаление."
        if db.one("SELECT item_id FROM bindings WHERE pool_item=? AND item_id!=?", (item_id, item_id)):
            return "Этот пул используется для продления. Сначала выберите другой пул в товаре продления."
        if db.one(
            "SELECT id FROM orders WHERE item_id=? AND historical=0 AND "
            "(stage IN ('rent_pending','preparing','sending','wait_selection','extending',"
            "'extension_ready','creating_delivery','lf_pending','lf_polling','review',"
            "'external_wait','external_confirm','external_pending') "
            "OR (stage='new' AND market_status='PAID' AND module!='confirm_only') "
            "OR (rental_uid IS NOT NULL AND expires_at>? AND market_status!='ROLLED_BACK')) LIMIT 1",
            (item_id, now()),
        ) or db.one(
            "SELECT o.id FROM own_leases l JOIN orders o ON o.id=l.order_id "
            "WHERE o.item_id=? AND l.state IN ('reserved','active') LIMIT 1",
            (item_id,),
        ):
            return "По товару ещё есть заказ в работе или действующая аренда. Завершите их перед удалением."
        if db.one(
            "SELECT id FROM listing_actions WHERE item_id=? AND state IN ('executing','uncertain')",
            (item_id,),
        ):
            return "По лоту ещё выполняется продвижение. Повторите удаление после завершения."
        if db.one(
            "SELECT j.id FROM jobs j JOIN orders o ON o.id=j.order_id "
            "WHERE o.item_id=? AND o.module='confirm_only' AND j.kind='mark_sent' "
            "AND j.state IN ('executing','uncertain')",
            (item_id,),
        ):
            return "Playerok ещё обрабатывает отметку выполнения. Повторите удаление после завершения."
        db.execute(
            "UPDATE jobs SET state='cancelled' WHERE kind='mark_sent' AND state='pending' AND "
            "order_id IN (SELECT id FROM orders WHERE item_id=? AND module='confirm_only' AND stage='new')",
            (item_id,),
        )
        db.execute("UPDATE orders SET stage='ignored' WHERE item_id=? AND stage='new'", (item_id,))
        db.execute("DELETE FROM external_bindings WHERE item_id=?", (item_id,))
        db.execute("DELETE FROM bindings WHERE item_id=?", (item_id,))
        for prefix in ("override", "auto_cost", "external_auto_hide", "delivery_hold", "global_hide"):
            db.execute("DELETE FROM settings WHERE key=?", (f"{prefix}:{item_id}",))
        db.audit("lot_detached", item_id)
    return None
