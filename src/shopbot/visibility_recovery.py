"""Durable visibility recovery used by Telegram and the console."""

import asyncio

from .models import ServiceError, now


async def visibility_item(market, item_id):
    return await getattr(market, "visibility_item", market.item)(item_id)


async def restore_visibility(db, market, *, retry=False):
    pending = db.get("visibility_test_pending")
    if not pending:
        return
    await market.profile()
    if market.user_id != pending["account_id"] or not market.visibility:
        raise ServiceError("visibility_wrong_account")
    item_id = pending["item_id"]
    item = await visibility_item(market, item_id)
    if (item.get("user") or {}).get("id") != market.user_id:
        raise ServiceError("visibility_wrong_account")
    phase = pending.get("phase", "legacy")
    db.set("visibility_last_status", item.get("status"))
    if item["status"] in market.visibility["hide"]["hidden_statuses"]:
        # A lost reply must not cause repeated restore mutations in the
        # background. A definite rejection can be retried by the admin.
        if phase == "restore_requested" or (phase == "restore_rejected" and not retry):
            raise ServiceError("visibility_restore_uncertain")
        db.set("visibility_test_pending", {**pending, "phase": "restore_requested"})
        try:
            await market.set_visible(item_id, True)
        except ServiceError as error:
            if not error.ambiguous:
                db.set("visibility_test_pending", {**pending, "phase": "restore_rejected"})
            raise
    elif item["status"] != "APPROVED":
        # Never republish a sold, blocked, removed or moderation listing.
        raise ServiceError("visibility_restore_uncertain")
    elif phase == "hide_requested" and not retry:
        # Hide may have succeeded despite a failed/stale verification read.
        # Do not erase recovery intent on an immediate APPROVED response.
        raise ServiceError("visibility_restore_uncertain")
    for attempt in range(3):
        item = await visibility_item(market, item_id)
        db.set("visibility_last_status", item.get("status"))
        if item["status"] != "APPROVED":
            raise ServiceError("visibility_restore_uncertain")
        if attempt < 2:
            await asyncio.sleep(0.25)
    db.set("visibility_test_pending", None)
    db.set("visibility_last_result", {"at": now(), "restored": True})
