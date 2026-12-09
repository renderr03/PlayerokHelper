"""Read-only market rates. Purchase accounting always keeps its original snapshot."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

import httpx

from .models import now

CBR = "https://www.cbr.ru/scripts/XML_daily.asp"
CRYPTO = "https://api.coingecko.com/api/v3/simple/price"


class Rates:
    def __init__(self, db, transport=None):
        self.db, self.transport = db, transport

    def value(self, unit):
        if unit == "RUB":
            return Decimal(1)
        row = self.db.get("fx:" + unit) or {}
        try:
            value = Decimal(str(row["value"]))
            if not value.is_finite() or value <= 0 or row["expires"] <= now():
                return None
            return value
        except (KeyError, ValueError, TypeError, InvalidOperation):
            return None

    def save(self, unit, value, source_at, source, age):
        value = Decimal(str(value))
        if not value.is_finite() or not Decimal("0.0001") <= value <= Decimal("1000000"):
            raise ValueError("Invalid rate")
        if not now() - age <= source_at <= now() + 300:
            raise ValueError("Stale rate")
        previous = self.db.get("fx:" + unit) or {}
        if previous.get("value") and now() - float(previous.get("at", 0) or 0) < 7 * 86400:
            old = Decimal(str(previous["value"]))
            if not old / 2 <= value <= old * 2:
                raise ValueError("Rate outlier")
        self.db.set(
            "fx:" + unit,
            {
                "value": str(value),
                "at": now(),
                "source_at": source_at,
                "expires": min(now() + (86400 if unit == "USD" else 3600), source_at + age),
                "source": source,
            },
        )

    async def refresh(self):
        if self.db.get("fx_next", 0) > now():
            return
        self.db.set("fx_next", now() + 1800)
        async with httpx.AsyncClient(transport=self.transport, timeout=12, follow_redirects=False) as client:
            results = await asyncio.gather(
                client.get(CBR),
                client.get(
                    CRYPTO,
                    params={
                        "ids": "the-open-network,tether",
                        "vs_currencies": "rub",
                        "include_last_updated_at": "true",
                    },
                ),
                return_exceptions=True,
            )
        for index, result in enumerate(results):
            try:
                if isinstance(result, Exception):
                    raise result
                result.raise_for_status()
                if len(result.content) > 256000:
                    raise ValueError("Large response")
                if index == 0:
                    if b"<!DOCTYPE" in result.content.upper():
                        raise ValueError("Invalid XML")
                    root = ElementTree.fromstring(result.content)
                    date = (
                        datetime.strptime(root.attrib["Date"], "%d.%m.%Y")
                        .replace(tzinfo=timezone.utc)
                        .timestamp()
                    )
                    row = next(r for r in root.findall("Valute") if r.findtext("CharCode") == "USD")
                    value = Decimal(row.findtext("Value").replace(",", ".")) / Decimal(
                        row.findtext("Nominal")
                    )
                    self.save("USD", value, date, "cbr.ru", 7 * 86400)
                else:
                    payload = result.json()
                    for token, unit in [("the-open-network", "TON"), ("tether", "USDT")]:
                        try:
                            row = payload[token]
                            self.save(unit, row["rub"], float(row["last_updated_at"]), "coingecko.com", 7200)
                        except (ValueError, KeyError, TypeError, InvalidOperation):
                            self.db.set("fx_error:" + unit, now())
                self.db.set("fx_source_ok:" + str(index), now())
            except (
                httpx.HTTPError,
                ValueError,
                KeyError,
                TypeError,
                StopIteration,
                InvalidOperation,
                ElementTree.ParseError,
            ):
                self.db.set("fx_source_error:" + str(index), now())
