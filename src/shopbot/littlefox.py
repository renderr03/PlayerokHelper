"""LittleFox API v1 async client with wholesale tier pricing and idempotent orders."""

from __future__ import annotations

import asyncio
import json
import re
import time
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from .models import ServiceError

IDEM_RE = re.compile(r"^[A-Za-z0-9:_-]{8,128}$")


def unit_price_kopeks(product: dict, quantity: int) -> int:
    """Return per-unit price in kopeks applying the best matching wholesale tier."""
    if quantity < 1:
        raise ValueError("Количество должно быть >= 1")
    unit = int(product["price_kopeks"])
    best_min = 0
    for tier in product.get("wholesale_tiers") or []:
        try:
            min_qty = int(tier["min_quantity"])
            tier_price = int(tier["unit_price_kopeks"])
        except (KeyError, TypeError, ValueError):
            continue
        if min_qty <= quantity and min_qty >= best_min:
            best_min = min_qty
            unit = tier_price
    if unit < 0:
        raise ValueError("Некорректная цена товара")
    return unit


def total_kopeks(product: dict, quantity: int) -> int:
    return unit_price_kopeks(product, quantity) * quantity


def _retry_after(headers) -> int:
    raw = headers.get("Retry-After", "30")
    try:
        return max(1, min(3600, int(raw)))
    except ValueError:
        try:
            return max(1, min(3600, int(parsedate_to_datetime(raw).timestamp() - time.time())))
        except (ValueError, TypeError, OverflowError):
            return 30


class LittleFox:
    def __init__(
        self,
        base_url: str = "https://littlefox-api.ru/api/v1",
        api_key: str = "",
        *,
        transport=None,
    ):
        self.configured = bool(api_key)
        self.base_url = (base_url or "https://littlefox-api.ru/api/v1").rstrip("/")
        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            timeout=30,
            follow_redirects=False,
            transport=transport,
        )
        self._lock = asyncio.Lock()
        self._not_before = 0.0

    async def close(self):
        await self.client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        read: bool = False,
    ) -> Any:
        attempts = 3 if read else 1
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        for attempt in range(attempts):
            if self._not_before > time.time():
                raise ServiceError(
                    "littlefox_rate_limit",
                    retry_after=max(1, int(self._not_before - time.time()) + 1),
                    ambiguous=not read,
                )
            try:
                async with self._lock:
                    response = await self.client.request(
                        method,
                        path,
                        params=params,
                        json=body,
                        headers=headers,
                    )
            except httpx.TransportError:
                if read and attempt + 1 < attempts:
                    await asyncio.sleep(2**attempt)
                    continue
                raise ServiceError("littlefox_network", ambiguous=not read) from None

            if response.status_code == 429:
                retry = _retry_after(response.headers)
                self._not_before = time.time() + retry
                raise ServiceError("littlefox_rate_limit", retry_after=retry, ambiguous=not read)

            try:
                payload = json.loads(response.content) if response.content else {}
            except (ValueError, TypeError):
                payload = None

            if response.status_code >= 500:
                if read and attempt + 1 < attempts:
                    await asyncio.sleep(2**attempt)
                    continue
                if response.status_code == 503 and isinstance(payload, dict):
                    code = str((payload.get("error") or {}).get("code") or "")
                    if code == "api_disabled":
                        raise ServiceError("littlefox_api_disabled", ambiguous=not read)
                    if code == "exchange_rate_unavailable":
                        raise ServiceError("littlefox_exchange_rate_unavailable", ambiguous=not read)
                raise ServiceError(f"littlefox_http_{response.status_code}", ambiguous=not read)

            if not isinstance(payload, dict):
                raise ServiceError("littlefox_invalid_response", ambiguous=not read)

            err_code = str((payload.get("error") or {}).get("code") or "")
            if response.status_code == 401 or err_code == "invalid_api_key":
                raise ServiceError("littlefox_auth_required")
            if response.status_code == 403 or err_code in {"key_disabled", "account_disabled"}:
                raise ServiceError("littlefox_access_denied")
            if response.status_code == 402 or err_code == "insufficient_balance":
                raise ServiceError("littlefox_insufficient_balance")
            if response.status_code == 404 or err_code in {"product_not_found", "order_not_found"}:
                raise ServiceError("littlefox_not_found")
            if response.status_code == 409:
                if err_code == "order_in_progress":
                    raise ServiceError("littlefox_order_in_progress", retry_after=10)
                if err_code == "price_changed":
                    raise ServiceError("littlefox_price_changed")
                if err_code == "out_of_stock":
                    raise ServiceError("littlefox_out_of_stock")
                if err_code == "idempotency_conflict":
                    raise ServiceError("littlefox_idempotency_conflict", ambiguous=True)
                if payload.get("data") and not read:
                    return payload["data"]
                raise ServiceError("littlefox_conflict", ambiguous=not read)

            if not response.is_success or not payload.get("ok"):
                raise ServiceError(f"littlefox_http_{response.status_code}", ambiguous=not read)
            if "data" not in payload:
                raise ServiceError("littlefox_invalid_response", ambiguous=not read)
            return payload["data"]

    async def me(self, currency: str = "RUB") -> dict[str, Any]:
        return await self.request("GET", "/me", params={"currency": currency}, read=True)

    async def products(
        self,
        *,
        page: int = 1,
        limit: int = 100,
        available: bool | None = None,
        lang: str = "ru",
        currency: str = "RUB",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "limit": limit, "lang": lang, "currency": currency}
        if available is not None:
            params["available"] = "true" if available else "false"
        return await self.request("GET", "/products", params=params, read=True)

    async def all_products(
        self, *, available: bool | None = None, lang: str = "ru", currency: str = "RUB"
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for page in range(1, 21):
            data = await self.products(
                page=page, limit=100, available=available, lang=lang, currency=currency
            )
            items.extend(data.get("items") or [])
            if not data.get("has_more"):
                break
        return items

    async def product(self, product_id: int, *, lang: str = "ru", currency: str = "RUB") -> dict[str, Any]:
        return await self.request(
            "GET", f"/products/{int(product_id)}", params={"lang": lang, "currency": currency}, read=True
        )

    async def create_order(
        self,
        product_id: int,
        quantity: int,
        max_total_kopeks: int,
        client_order_id: str,
        idempotency_key: str,
        *,
        currency: str = "RUB",
    ) -> dict[str, Any]:
        if not IDEM_RE.fullmatch(idempotency_key):
            raise ValueError("Invalid LittleFox Idempotency-Key")
        if not 1 <= int(quantity) <= 100:
            raise ServiceError("littlefox_invalid_quantity")
        if not 1 <= int(max_total_kopeks) <= 100_000_000:
            raise ServiceError("purchase_limit_exceeded")
        body = {
            "product_id": int(product_id),
            "quantity": int(quantity),
            "max_total_kopeks": int(max_total_kopeks),
            "client_order_id": str(client_order_id)[:128],
        }
        return await self.request(
            "POST",
            "/orders",
            params={"currency": currency},
            body=body,
            idempotency_key=idempotency_key,
            read=False,
        )

    async def get_order(self, order_id: str, *, currency: str = "RUB") -> dict[str, Any]:
        return await self.request("GET", f"/orders/{order_id}", params={"currency": currency}, read=True)

    async def transactions(self, *, page: int = 1, limit: int = 50, currency: str = "RUB") -> dict[str, Any]:
        return await self.request(
            "GET", "/transactions", params={"page": page, "limit": limit, "currency": currency}, read=True
        )
