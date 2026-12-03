"""
Hourly position update → #signals: how YOUR holdings are doing.

Your positions are private, so they are NOT stored in this (public) repo. They come from the
MY_POSITIONS secret / .env value, as JSON, for example:
    MY_POSITIONS=[{"symbol": "SOL", "invested": 64, "entry": 65.10, "bought": "2026-12-03T13:30:00Z"}]
  - invested: dollars you put in
  - entry:    the price you paid per coin (your app calls it "average cost")
  - bought:   when you bought (UTC), used for "high/low since you bought"

Facts only: price, moves and your gain/loss. It never says buy or sell.

    python position.py            # post now
    python position.py --dry-run  # print instead of sending
"""

import argparse
import json
import os
from datetime import datetime, timedelta, timezone

import requests

from discord_cards import GRAY, asof, card, cpct, posted_now, price, send_cards, stripe

HEADERS = {"User-Agent": "price-alert-bot position tracker"}


def positions():
    raw = os.getenv("MY_POSITIONS", "").strip()
    return json.loads(raw) if raw else []


def candles(symbol, hours=48):
    """Hourly candles from Coinbase: list of (start_time, low, high, open, close, volume), oldest first."""
    end = datetime.now(timezone.utc)
    r = requests.get(f"https://api.exchange.coinbase.com/products/{symbol}-USD/candles",
                     params={"granularity": 3600, "start": (end - timedelta(hours=hours)).isoformat(),
                             "end": end.isoformat()}, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return sorted(r.json())


def spot(symbol):
    r = requests.get(f"https://api.coinbase.com/v2/prices/{symbol}-USD/spot", headers=HEADERS, timeout=10)
    r.raise_for_status()
    return float(r.json()["data"]["amount"]), datetime.now(timezone.utc)


def position_card(p):
    sym = p["symbol"].upper()
    now_price, when = spot(sym)
    c = candles(sym, 48)
    # Key each candle by when it ENDED (start + 1h), so "1 hour ago" really means the price 1 hour ago
    closes = {datetime.fromtimestamp(x[0], timezone.utc) + timedelta(hours=1): x[4] for x in c}
    def ago(h):
        t = max(t for t in closes if t <= when - timedelta(hours=h)) if any(t <= when - timedelta(hours=h) for t in closes) else None
        return closes[t] if t else None
    p1, p24 = ago(1), ago(24)

    fields = [
        ("Last hour", cpct(now_price / p1 - 1, 1) if p1 else "⚪ n/a", True),
        ("Last 24 hours", cpct(now_price / p24 - 1, 1) if p24 else "⚪ n/a", True),
    ]
    color = stripe(now_price / p1 - 1) if p1 else GRAY
    entry = p.get("entry")
    if entry:
        invested = float(p.get("invested", 0))
        coins = invested / entry
        value = coins * now_price
        gain = value - invested
        fields += [
            ("Your position", f"**${value:,.2f}** (you put in ${invested:,.2f})", False),
            ("Gain / loss", f"{cpct(now_price / entry - 1, 1)} · **{'+' if gain >= 0 else '-'}${abs(gain):,.2f}**", True),
            ("You bought at", price(entry), True),
            ("Coins held", f"{coins:.4f} {sym}", True),
        ]
        color = stripe(gain / invested)
        if p.get("bought"):
            since = [x for x in c if datetime.fromtimestamp(x[0], timezone.utc) >= datetime.fromisoformat(p["bought"].replace("Z", "+00:00")) - timedelta(hours=1)]
            if since:
                hi, lo = max(x[2] for x in since), min(x[1] for x in since)
                fields.append(("Since you bought", f"high {price(hi)} ({cpct(hi / entry - 1, 1)}) · "
                                                   f"low {price(lo)} ({cpct(lo / entry - 1, 1)})", False))
    else:
        fields.append(("Your position", "_Add your buy price (`entry`) to see your gain/loss._", False))

    return card(title=f"💼 Your {sym} · {price(now_price)}",
                description=f"{asof(when)}\n{posted_now()}", color=color, fields=fields,
                footer="Hourly position update · facts only, not advice · fees not included")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    cards = []
    for p in positions():
        try:
            cards.append(position_card(p))
        except Exception as e:
            print(f"couldn't build {p.get('symbol')}: {type(e).__name__}")
    if cards:
        send_cards(cards, dry_run=args.dry_run)
    else:
        print("no positions set (MY_POSITIONS is empty)")


if __name__ == "__main__":
    main()
