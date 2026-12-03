"""
Price Alert Bot
===============
Watches crypto and stock prices and posts an alert to Discord when:
  1. a price goes ABOVE or BELOW a level you set, or
  2. a price MOVES by a big percentage within a time window.

Your settings live in watchlist.yaml. Your Discord webhook lives in .env
(or, in the cloud, in a GitHub Secret).

Run it:
    .venv/bin/python bot.py            # runs forever, checking every few minutes
    .venv/bin/python bot.py --once     # does one check and exits (this is what the cloud runs)
    .venv/bin/python bot.py --test-discord   # sends one test message to Discord

If no Discord webhook is set, alerts are just printed in the terminal.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import requests
import yaml
import yfinance as yf
from dotenv import load_dotenv

from discord_cards import asof, posted_now, with_mention

current_price_time = None  # time of the price being checked right now (set in run_check)

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

# Files are found relative to this script, so it works no matter where you run it from.
HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(HERE, ".env"))  # reads secrets from .env into environment variables
WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()

# The bot's memory lives in state.json, so it remembers between runs (important in the
# cloud, where every run starts fresh). It stores:
#   "levels": which above/below alerts have already fired, so they don't repeat
#   "moves":  when each symbol last sent a "% move" alert (for the cooldown)
STATE_FILE = os.path.join(HERE, "state.json")

HEADERS = {"User-Agent": "price-alert-bot"}

# How far off a past price can be from the exact window start and still count.
# (Stops after-hours stock data from being compared to yesterday's prices.)
TOLERANCE_SECONDS = 15 * 60


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def load_watchlist():
    with open(os.path.join(HERE, "watchlist.yaml")) as f:
        return yaml.safe_load(f)


def load_state():
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    state.setdefault("levels", {})
    state.setdefault("moves", {})
    return state


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


# ---------------------------------------------------------------------------
# Getting prices
# ---------------------------------------------------------------------------

def get_crypto_price(symbol):
    """Live spot price in USD from Coinbase's free public API. Returns (price, time of the price)."""
    url = f"https://api.coinbase.com/v2/prices/{symbol}-USD/spot"
    resp = requests.get(url, headers=HEADERS, timeout=10)
    resp.raise_for_status()  # turns HTTP errors (like 404 for an unknown coin) into Python errors
    return float(resp.json()["data"]["amount"]), datetime.now(timezone.utc)


def get_crypto_history(symbol):
    """
    Recent 5-minute "candles" from Coinbase. A candle summarizes one 5-minute slice of time.
    Returns a list of (timestamp, closing price), oldest first.
    """
    url = f"https://api.exchange.coinbase.com/products/{symbol}-USD/candles"
    resp = requests.get(url, params={"granularity": 300}, headers=HEADERS, timeout=10)
    resp.raise_for_status()
    # Each candle is [start_time, low, high, open, close, volume], newest first.
    # A candle's close happens 5 minutes after its start.
    return sorted((c[0] + 300, float(c[4])) for c in resp.json())


def get_crypto_daily(symbol):
    """Daily (high, low) for recent COMPLETED days from Coinbase, oldest first."""
    url = f"https://api.exchange.coinbase.com/products/{symbol}-USD/candles"
    resp = requests.get(url, params={"granularity": 86400}, headers=HEADERS, timeout=10)
    resp.raise_for_status()
    candles = sorted(resp.json())  # [start_time, low, high, open, close, volume]
    return [(float(c[2]), float(c[1])) for c in candles[:-1]]  # drop today's unfinished day


def get_stock_price(symbol):
    """
    Latest stock/ETF trade from Yahoo Finance (free, can be ~15 min delayed).
    Returns (price, exact time of that trade). Uses 1-minute bars so we know the exact time;
    when the market is closed, that's the last trade of the session.
    """
    df = yf.Ticker(symbol).history(period="5d", interval="1m")
    if df.empty:
        raise ValueError(f"no price returned for {symbol}")
    when = df.index[-1].to_pydatetime().astimezone(timezone.utc) + timedelta(minutes=1)  # end of that minute
    return float(df["Close"].iloc[-1]), when


def get_stock_history(symbol):
    """Recent 5-minute prices from Yahoo Finance. Returns (timestamp, price), oldest first."""
    df = yf.Ticker(symbol).history(period="2d", interval="5m")
    return [(int(ts.timestamp()) + 300, float(close)) for ts, close in df["Close"].items()]


def get_stock_daily(symbol):
    """Daily (high, low) for recent COMPLETED trading days from Yahoo, oldest first."""
    df = yf.Ticker(symbol).history(period="3mo", interval="1d")
    today = datetime.now(df.index.tz).date() if len(df) else None
    rows = [(float(h), float(l)) for ts, h, l in zip(df.index, df["High"], df["Low"])
            if ts.date() != today]  # drop today's unfinished day
    return rows


# ---------------------------------------------------------------------------
# Sending alerts
# ---------------------------------------------------------------------------

def send_alert(message, price_time=None):
    """
    Post to Discord if a webhook is set, otherwise just print it.
    Every alert gets an exact timestamp: when the price was recorded, and when it was posted.
    """
    log(f"ALERT: {message}")
    price_time = price_time or current_price_time
    stamp = asof(price_time) if price_time else ""
    message = f"{message}\n{stamp}\n{posted_now()}".replace("\n\n", "\n")
    if not WEBHOOK_URL:
        return
    try:
        resp = requests.post(WEBHOOK_URL, json=with_mention({"content": message}), timeout=10)
        resp.raise_for_status()
    except requests.RequestException as e:
        # str(e) can include the URL, so don't print it (the URL is a secret).
        log(f"  (couldn't send to Discord: {type(e).__name__})")


def fmt(price):
    """Pretty-print a price: $97,123.45 for big numbers, more decimals for tiny ones."""
    return f"${price:,.2f}" if price >= 1 else f"${price:.6f}"


# ---------------------------------------------------------------------------
# Checking the rules
# ---------------------------------------------------------------------------

def level_alert(label, state_key, crossed, text, state):
    """
    Level alerts fire ONCE when a price crosses the line, then "re-arm" only after the
    price goes back across. That way you don't get spammed every 5 minutes.
    """
    if crossed and not state["levels"].get(state_key):
        send_alert(text)
        state["levels"][state_key] = True
    elif not crossed:
        state["levels"].pop(state_key, None)  # re-arm


def check_levels(label, key, price, rule, state):
    """Fixed levels you type in watchlist.yaml (above: / below:)."""
    for direction in ("above", "below"):
        level = rule.get(direction)
        if level is None:
            continue
        crossed = price > level if direction == "above" else price < level
        arrow = "📈" if direction == "above" else "📉"
        level_alert(label, f"{key}:{direction}:{level}", crossed,  # level in key: editing it re-arms
                    f"{arrow} **{label}** is {direction} {fmt(level)}: now {fmt(price)}", state)


def check_range(label, key, price, rule, daily_fn, symbol, state):
    """
    Range breaks: alert when price goes above the highest high (or below the lowest low)
    of the last `range_days` completed days. Recalculated every check, so it never goes stale.
    """
    days = rule.get("range_days")
    if not days:
        return
    recent = daily_fn(symbol)[-days:]
    if len(recent) < days * 0.8:
        return  # not enough history (e.g. a brand-new coin)
    high = max(h for h, _ in recent)
    low = min(l for _, l in recent)
    level_alert(label, f"{key}:range_high", price > high,
                f"📈 **{label}** broke above its {days}-day high ({fmt(high)}): now {fmt(price)}", state)
    level_alert(label, f"{key}:range_low", price < low,
                f"📉 **{label}** broke below its {days}-day low ({fmt(low)}): now {fmt(price)}", state)


def check_move(label, key, price, rule, history_fn, symbol, cooldown_minutes, state, now):
    """
    Move alerts compare the current price to the price `move_window_minutes` ago,
    using recent price history downloaded from the data source.
    """
    pct = rule.get("move_percent")
    if pct is None:
        return
    window = rule.get("move_window_minutes", 60) * 60
    target = now - window

    # Find the last recorded price at or before the start of the window.
    past = [(t, p) for (t, p) in history_fn(symbol) if t <= target]
    if not past:
        return
    then_time, then_price = past[-1]
    if target - then_time > TOLERANCE_SECONDS:
        return  # no data near the window start (e.g. stock market closed), skip

    change = (price - then_price) / then_price * 100
    if abs(change) < pct:
        return
    last = state["moves"].get(key)
    if last is not None and now - last < cooldown_minutes * 60:
        return  # already alerted recently, stay quiet

    mins = round((now - then_time) / 60)
    emoji = "🚀" if change > 0 else "🔻"
    send_alert(f"{emoji} **{label}** moved {change:+.2f}% in ~{mins} min: now {fmt(price)}")
    state["moves"][key] = now


def run_check(config, state):
    global current_price_time  # remembered so every alert shows when its price is from
    cooldown = config.get("cooldown_minutes", 60)
    groups = [
        ("crypto", get_crypto_price, get_crypto_history, get_crypto_daily),
        ("stocks", get_stock_price, get_stock_history, get_stock_daily),
    ]
    now = time.time()

    for group, get_price, get_history, get_daily in groups:
        for rule in config.get(group) or []:
            symbol = str(rule["symbol"]).upper()
            label = rule.get("name", symbol)
            key = f"{group}:{symbol}"
            try:
                price, current_price_time = get_price(symbol)
                log(f"  {label}: {fmt(price)}")
                check_levels(label, key, price, rule, state)
                check_range(label, key, price, rule, get_daily, symbol, state)
                check_move(label, key, price, rule, get_history, symbol, cooldown, state, now)
            except Exception as e:
                # One bad symbol or network hiccup shouldn't crash the whole bot.
                log(f"  {symbol}: skipped ({type(e).__name__}: {e})")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Crypto & stock price alerts to Discord")
    parser.add_argument("--once", action="store_true", help="run one check and exit")
    parser.add_argument("--test-discord", action="store_true", help="send a test message and exit")
    args = parser.parse_args()

    if args.test_discord:
        if not WEBHOOK_URL:
            sys.exit("No DISCORD_WEBHOOK_URL set yet. See README.md step 2.")
        send_alert("✅ Price Alert Bot is connected!")
        return

    if not WEBHOOK_URL:
        log("No Discord webhook set: alerts will only print here. (See README.md)")

    while True:
        config = load_watchlist()  # re-read each time, so edits apply without restarting
        state = load_state()
        log("Checking prices...")
        run_check(config, state)
        save_state(state)
        if args.once:
            break
        minutes = config.get("check_every_minutes", 5)
        time.sleep(minutes * 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped. Bye!")
