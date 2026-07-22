#!/usr/bin/env python3
"""Probe one Telegram public channel page structure."""
from __future__ import annotations

import re
import sys
import urllib.request

channel = sys.argv[1] if len(sys.argv) > 1 else "Quark_Movies"
url = f"https://t.me/s/{channel}"
req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
print("url", url, "len", len(html))

links = re.findall(r"https?://[^\s\"'<>]+", html)
interesting = [
    l
    for l in links
    if any(
        x in l
        for x in (
            "quark",
            "pan.baidu",
            "aliyundrive",
            "alipan",
            "115.com",
            "xunlei",
            "123pan",
            "cloud.189",
            "uc.cn",
            "drive.uc",
        )
    )
]
print("interesting", len(interesting))
for l in interesting[:25]:
    print(l[:200])

texts = re.findall(
    r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', html, re.S
)
print("texts", len(texts))
for t in texts[:3]:
    clean = re.sub(r"<[^>]+>", " ", t)
    clean = re.sub(r"\s+", " ", clean).strip()
    print("MSG:", clean[:300])

print("before", re.findall(r"before=(\d+)", html)[:8])
print("data-post", re.findall(r'data-post="([^"]+)"', html)[:8])
