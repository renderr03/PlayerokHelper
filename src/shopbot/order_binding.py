"""Resolve Playerok purchase snapshots to configured listings, without fuzzy matching."""

import asyncio
from dataclasses import replace

from .models import ServiceError, now


def same_product(deal, item, seller):
    identity = deal.item_identity or {}
    return (
        bool(seller)
        and identity.get("seller") == seller
        and (item.get("user") or {}).get("id") == seller
        and bool(deal.title)
        and item.get("name") == deal.title
        and bool(identity.get("game"))
        and (item.get("game") or {}).get("id") == identity["game"]
        and bool(identity.get("category"))
        and (item.get("category") or {}).get("id") == identity["category"]
        and isinstance(identity.get("description"), str)
        and item.get("description") == identity["description"]
        and sorted(a["id"] for a in item.get("attachments") or [] if a.get("id"))
        == identity.get("attachments", [])
    )


async def resolve(engine, deal):
    db, market = engine.db, engine.market
    saved = db.get("order_binding:" + deal.id, {})
    seller = market.user_id
    if saved.get("snapshot_item_id") == deal.item_id and saved.get("seller") == seller:
        if db.one("SELECT item_id FROM bindings WHERE item_id=?", (saved.get("item_id"),)):
            return replace(deal, item_id=saved["item_id"], snapshot_item_id=deal.item_id)
    if db.one("SELECT item_id FROM bindings WHERE item_id=?", (deal.item_id,)):
        return deal
    old = engine.order(deal.id)
    if (
        deal.status != "PAID"
        or deal.problem
        or not deal.item_identity
        or deal.created_at < db.get("cutoff", now())
        or old
        and (old["historical"] or old["stage"] != "ignored" or not engine.untouched_order(old))
    ):
        return deal
    attempt = db.get("binding_resolution:" + deal.id, {})
    if attempt.get("at", 0) > now() - 60:
        return deal
    reason = "not_found"
    match = None
    try:
        async with asyncio.timeout(15):
            slug = deal.item_identity.get("slug")
            if slug:
                try:
                    candidate = await market.item_by_slug(slug)
                except ServiceError:
                    candidate = None
                if (
                    candidate
                    and same_product(deal, candidate, seller)
                    and db.one("SELECT item_id FROM bindings WHERE item_id=?", (candidate["id"],))
                ):
                    match = candidate["id"]
            if not match:
                candidates = {}
                count = 0
                async for item in market.own_items():
                    count += 1
                    if count > 4000:
                        raise ServiceError("binding_catalog_incomplete")
                    if (item.get("user") or {}).get("id") != seller or item.get("id") == deal.item_id:
                        continue
                    if item.get("status") in {"SOLD", "REMOVED"} and not db.one(
                        "SELECT item_id FROM bindings WHERE item_id=?", (item["id"],)
                    ):
                        continue
                    if item.get("name") == deal.title:
                        candidates[item["id"]] = item
                if len(candidates) > 10:
                    reason = "ambiguous"
                else:
                    matches = []
                    for item_id in candidates:
                        item = await market.item(item_id)
                        if item and same_product(deal, item, seller):
                            matches.append(item_id)
                    if len(matches) == 1 and db.one(
                        "SELECT item_id FROM bindings WHERE item_id=?", (matches[0],)
                    ):
                        match = matches[0]
                    elif len(matches) > 1:
                        reason = "ambiguous"
    except (ServiceError, TimeoutError, ValueError, TypeError, KeyError, AttributeError):
        reason = "unavailable"
    db.set("binding_resolution:" + deal.id, {"reason": "resolved" if match else reason, "at": now()})
    if not match:
        return deal
    db.set(
        "order_binding:" + deal.id,
        {
            "snapshot_item_id": deal.item_id,
            "item_id": match,
            "seller": seller,
        },
    )
    db.audit("purchase_snapshot_resolved", deal.id)
    return replace(deal, item_id=match, snapshot_item_id=deal.item_id)
