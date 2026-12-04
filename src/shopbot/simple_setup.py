"""Conservative defaults for product forms; no financial checks are removed."""

import re

PLATFORMS = {
    "telegram": ("Telegram", ["t.me"], (r"telegram", r"телеграм", r"\bтг\b")),
    "vk": ("ВКонтакте", ["vk.com", "www.vk.com", "vk.ru", "www.vk.ru"], (r"\bvk\b", r"вконтакте")),
    "youtube": ("YouTube", ["youtube.com", "www.youtube.com", "youtu.be"], (r"youtube", r"ютуб")),
    "tiktok": ("TikTok", ["tiktok.com", "www.tiktok.com"], (r"tiktok", r"тикток")),
    "instagram": ("Instagram", ["instagram.com", "www.instagram.com"], (r"instagram", r"инстаграм")),
    "twitch": ("Twitch", ["twitch.tv", "www.twitch.tv"], (r"twitch", r"твич")),
    "x": (
        "X / Twitter",
        ["x.com", "www.x.com", "twitter.com", "www.twitter.com"],
        (r"twitter", r"твиттер", r"\bx\.com\b"),
    ),
}


def service_domains(service):
    title = str(service.get("name") or "").casefold()
    matches = [
        domains for _, domains, patterns in PLATFORMS.values() if any(re.search(p, title) for p in patterns)
    ]
    return matches[0] if len(matches) == 1 else None
