"""
Helpers for sending nicely formatted Discord "embeds" (cards with a colored side stripe).
Used by signals.py and digest.py so everything in #signals looks consistent.

Colors inside the text use 🟢 / 🔴 emojis, because Discord can't color regular text and
emojis look the same on desktop and phone.
"""

import json
import os
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(HERE, ".env"))
# Signals channel if set, otherwise the price-alerts channel.
WEBHOOK = (os.getenv("DISCORD_SIGNALS_WEBHOOK_URL", "").strip()
           or os.getenv("DISCORD_WEBHOOK_URL", "").strip())
# #scanner channel. If it isn't set, scanner cards are NOT sent anywhere (just printed),
# so they never end up mixed into another channel.
SCANNER_WEBHOOK = os.getenv("DISCORD_SCANNER_WEBHOOK_URL", "").strip()
# #coinbase channel: hourly updates on your own holdings. Falls back to #signals until it's set.
COINBASE_WEBHOOK = os.getenv("DISCORD_COINBASE_WEBHOOK_URL", "").strip() or WEBHOOK

# Your Discord user ID (a number). When set, every post @mentions you so your phone/desktop
# notifies you even if the channel is muted. Mentions only notify from the message text,
# not from inside a card, so it goes in the text line above the cards.
MENTION_ID = os.getenv("DISCORD_MENTION_USER_ID", "").strip()


def with_mention(payload):
    """Add '<@you>' to the start of a message payload, and allow Discord to ping only you."""
    if MENTION_ID.isdigit():
        payload["content"] = f"<@{MENTION_ID}> " + payload.get("content", "")
        payload["allowed_mentions"] = {"users": [MENTION_ID]}
    return payload


# Side-stripe colors (Discord wants them as numbers)
GREEN = 0x2ECC71
RED = 0xE74C3C
BLUE = 0x5865F2
GRAY = 0x8A8F98
PURPLE = 0x9B59B6


def dot(x, flat=0.0005):
    """🟢 for positive, 🔴 for negative, ⚪ for (almost) zero or unknown."""
    if x is None or x != x:
        return "⚪"
    if abs(x) < flat:
        return "⚪"
    return "🟢" if x > 0 else "🔴"


def cpct(x, decimals=0):
    """A colored, signed percentage: '🟢 +12%' / '🔴 -3.4%'."""
    if x is None or x != x:
        return "⚪ n/a"
    if dot(x) == "⚪":
        return f"⚪ {0:.{decimals}%}"  # avoid a confusing "-0.0%"
    return f"{dot(x)} {x:+.{decimals}%}"


def stripe(x):
    """Side-stripe color matching dot(): green up, red down, gray flat."""
    return {"🟢": GREEN, "🔴": RED}.get(dot(x), GRAY)


def ts(when):
    """
    A Discord time tag. Discord shows it in the VIEWER'S own time zone, plus how long ago:
    e.g. "December 3, 2026 10:04 PM (5 minutes ago)". `when` = datetime, pandas Timestamp or ISO text.
    """
    if isinstance(when, str):
        when = datetime.fromisoformat(when)
    unix = int(when.timestamp())
    return f"<t:{unix}:f> (<t:{unix}:R>)"


def asof(when, label="Price as of"):
    """'🕒 Price as of <time> (<x ago>)', with a note when stock data is old because the market is closed."""
    if isinstance(when, str):
        when = datetime.fromisoformat(when)
    stale = (datetime.now(timezone.utc) - when).total_seconds() > 30 * 60
    note = " · _last trade (market closed or data delayed)_" if stale else ""
    return f"🕒 {label} {ts(when)}{note}"


def posted_now():
    return f"📮 Posted {ts(datetime.now(timezone.utc))}"


def price(p):
    return f"${p:,.2f}" if p >= 1 else f"${p:.6f}"


def card(title, description="", color=GRAY, fields=None, footer=None, timestamp=None):
    e = {"title": title[:256], "description": description[:4096], "color": color}
    if fields:
        e["fields"] = [{"name": n[:256], "value": (v or "–")[:1024], "inline": inline}
                       for n, v, inline in fields][:25]
    if footer:
        e["footer"] = {"text": footer[:2048]}
    # Every card shows when it was posted (Discord displays it in the footer, in your time zone)
    e["timestamp"] = timestamp or datetime.now(timezone.utc).isoformat()
    return e


def send_cards(cards, dry_run=False, content=None, webhook=None):
    """
    Send cards, 10 per message (Discord's limit). `content` is a text line above the first batch.
    `webhook` picks the channel. Default: #signals (or price alerts if #signals isn't set).
    """
    url = WEBHOOK if webhook is None else webhook
    for i in range(0, len(cards), 10):
        payload = {"embeds": cards[i:i + 10]}
        if content and i == 0:
            payload["content"] = content
        with_mention(payload)   # every message pings you (if DISCORD_MENTION_USER_ID is set)
        if dry_run or not url:
            print(json.dumps(payload, indent=1, ensure_ascii=False))
            continue
        try:
            requests.post(url, json=payload, timeout=10).raise_for_status()
        except requests.RequestException as e:
            # Don't print e itself: it can contain the webhook URL (a secret)
            print(f"couldn't send to Discord: {type(e).__name__}")
