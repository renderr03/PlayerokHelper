"""Bounded image transport and encrypted storage; no session credentials on CDN requests."""

import base64
import hashlib
import io
import ipaddress
import json
import warnings
from urllib.parse import urlsplit

import aiohttp
from PIL import Image, ImageOps, UnidentifiedImageError

from .models import ServiceError, now

MAX_BYTES = 8 * 1024 * 1024
MAX_IMAGES = 10


class PublicResolver(aiohttp.resolver.ThreadedResolver):
    async def resolve(self, host, port=0, family=0):
        rows = await super().resolve(host, port, family)
        if not rows or any(not ipaddress.ip_address(row["host"]).is_global for row in rows):
            raise OSError("Non-public media address")
        return rows


def image_bytes(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError("Изображение больше 8 МБ")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as im:
                if im.width * im.height > 16_000_000 or im.format not in {"JPEG", "PNG", "WEBP"}:
                    raise ValueError("Нужна фотография JPG, PNG или WebP до 16 мегапикселей")
                im.load()
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((3000, 3000))
                result = io.BytesIO()
                im.save(result, "JPEG", quality=90)
                data = result.getvalue()
                if len(data) > MAX_BYTES:
                    raise ValueError("Изображение больше 8 МБ")
                return data
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("Не удалось прочитать изображение. Пришлите фото в JPG или PNG.") from None


async def download_image(url):
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ServiceError("media_url_invalid") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or port not in {443, None}
    ):
        raise ServiceError("media_url_invalid")
    try:
        if not ipaddress.ip_address(parsed.hostname).is_global:
            raise ServiceError("media_url_invalid")
    except ValueError:
        pass
    connector = aiohttp.TCPConnector(resolver=PublicResolver(), limit=2)
    try:
        async with aiohttp.ClientSession(
            connector=connector, timeout=aiohttp.ClientTimeout(total=20), trust_env=False
        ) as client:
            async with client.get(url, allow_redirects=False) as response:
                if response.status != 200 or (response.content_length or 0) > MAX_BYTES:
                    raise ServiceError("media_download_failed")
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise ServiceError("media_too_large")
                return image_bytes(bytes(data))
    except (aiohttp.ClientError, TimeoutError, ValueError, OSError):
        raise ServiceError("media_download_failed") from None


class Media:
    def __init__(self, db):
        self.db = db

    def save(self, data):
        key = hashlib.sha256(data).hexdigest()
        self.db.execute(
            "INSERT OR IGNORE INTO media_objects VALUES (?,?,?)",
            (key, self.db.encrypt(base64.b64encode(data).decode()), now()),
        )
        return key

    def load(self, key):
        row = self.db.one("SELECT ciphertext FROM media_objects WHERE id=?", (key,))
        if not row:
            raise ServiceError("media_expired")
        return base64.b64decode(self.db.decrypt(row["ciphertext"]))

    def incoming(self, message):
        if message.images:
            self.db.execute(
                "INSERT INTO message_media VALUES (?,?,?) ON CONFLICT(message_id) DO UPDATE SET ciphertext=excluded.ciphertext",
                (message.id, self.db.encrypt(json.dumps(message.images)), now()),
            )

    def attachments(self, message_id):
        row = self.db.one("SELECT ciphertext FROM message_media WHERE message_id=?", (message_id,))
        return json.loads(self.db.decrypt(row["ciphertext"])) if row else []

    def outbound(self, outbox_id):
        row = self.db.one("SELECT ciphertext FROM outbox_media WHERE outbox_id=?", (outbox_id,))
        return json.loads(self.db.decrypt(row["ciphertext"])) if row else None

    async def send(self, market, row, text):
        attachments = self.outbound(row["id"])
        if not attachments:
            return await market.send_message(row["target"], text)
        for attachment in attachments:
            if not attachment.get("remote"):
                attachment["remote"] = await market.upload_image(row["target"], self.load(attachment["id"]))
                self.db.execute(
                    "UPDATE outbox_media SET ciphertext=? WHERE outbox_id=?",
                    (self.db.encrypt(json.dumps(attachments)), row["id"]),
                )
        return await market.send_message(row["target"], text, images=[a["remote"] for a in attachments])

    def matches(self, row, message, text):
        attachments = self.outbound(row["id"])
        if not attachments:
            return message.text == text and not message.images
        expected = [a.get("remote") for a in attachments]
        actual = [a.get("id") for a in message.images]
        return bool(all(expected)) and sorted(expected) == sorted(actual) and message.text == text

    def prune(self):
        cutoff = now() - 30 * 86400
        self.db.execute("DELETE FROM message_media WHERE created_at<?", (cutoff,))
        protected = set()
        for row in self.db.all(
            "SELECT a.ciphertext FROM outbox_media a JOIN outbox b ON b.id=a.outbox_id WHERE b.state IN ('pending','sending','uncertain')"
        ):
            protected.update(a["id"] for a in json.loads(self.db.decrypt(row["ciphertext"])))
        removed = 0
        for row in self.db.all("SELECT id FROM media_objects WHERE created_at<?", (cutoff,)):
            if row["id"] not in protected:
                self.db.execute("DELETE FROM media_objects WHERE id=?", (row["id"],))
                removed += 1
                if removed >= 200:
                    break
        self.db.execute(
            "DELETE FROM outbox_media WHERE outbox_id IN (SELECT id FROM outbox WHERE state NOT IN ('pending','sending','uncertain') AND created_at<?)",
            (cutoff,),
        )
