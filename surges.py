"""
Live surge alerts → #signals. Called by market_scan.py every 30 minutes.

A "surge" = a big jump that is happening RIGHT NOW, on heavy volume:
  - crypto (top 100 Coinbase coins, 24/7): up 15%+ over the last 24 hours on 2×+ normal volume
  - stocks (S&P 500, during market hours): up 7%+ today on a pace of 2×+ normal daily volume

Last year each of these fired about 1–2 times a day across the whole market (checked in
strategy-lab), so #signals stays readable. Your 8 watchlist symbols are skipped: their
sudden moves already go to the price-alerts channel.

A surge is a fact about what already happened. It doesn't say what comes next.
"""

import json
import os
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
import yfinance as yf

import universe as u
import desk
from discord_cards import GREEN, card, cpct, price, send_cards, ts

THRESHOLD = {"crypto": 0.15, "stocks": 0.07}   # minimum jump
VOL_MULTIPLE = 2.0                             # minimum volume vs normal
MIN_DOLLAR_VOL = 1e6                           # ignore coins barely trading
NY = "America/New_York"

# 📊 How past crypto pumps played out (copied from strategy-lab/coingecko_study.py; re-copy when it's re-run)
STUDY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "coingecko_study_summary.json")


def study_odds():
    """One card field: how 'up 15%+ in a day on 2× volume' coins did over the next 10 days in the study."""
    try:
        with open(STUDY_FILE) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    s, b = d["surge"], d["base"]

    def half(h, when):
        dot = "🟢" if s[h]["avg"] > b[h]["avg"] else "🔴"
        return (f"{dot} {when}: avg **{s[h]['avg'] * 100:+.1f}%** vs {b[h]['avg'] * 100:+.1f}% for a random coin · "
                f"{s[h]['hit'] * 100:.0f}% went +{d['jump'] * 100:.0f}% higher ({s[h]['n']} cases)")
    return ("📊 How pumps like this played out next",
            f"{half('train', 'Jun–Sep')}\n{half('test', 'Oct–Nov')}\n"
            f"_Mixed and unproven: {d['coins']} coins, 6 months of CoinGecko data, "
            f"{d['hold_days']}-day hold after fees._", False)


def crypto_surges(skip):
    """Coins up 15%+ in 24h on 2× normal volume. Uses Coinbase's free stats (one request)."""
    top = set(u.top_crypto(100).symbol) - skip
    stats = requests.get("https://api.exchange.coinbase.com/products/stats", headers=u.HEADERS, timeout=30).json()
    now = datetime.now(timezone.utc)
    out = []
    for sym in top:
        s = stats.get(f"{sym}-USD", {})
        try:
            d, m = s["stats_24hour"], s["stats_30day"]
            last, open_, vol = float(d["last"]), float(d["open"]), float(d["volume"])
            avg = float(m["volume"]) / 30
        except (KeyError, TypeError, ValueError):
            continue
        if open_ <= 0 or avg <= 0:
            continue
        change, ratio, dollar = last / open_ - 1, vol / avg, vol * last
        if change >= THRESHOLD["crypto"] and ratio >= VOL_MULTIPLE and dollar >= MIN_DOLLAR_VOL:
            out.append({"market": "crypto", "symbol": sym, "name": sym, "price": last, "change": change,
                        "vol_ratio": ratio, "dollar_vol": dollar, "time": now, "window": "last 24 hours"})
    return out


def market_open_fraction(now):
    """How far through today's US session we are (0–1), or None if the market is closed."""
    ny = now.astimezone(pd.Timestamp(0, tz=NY).tz)
    if ny.weekday() >= 5:
        return None
    open_, close = ny.replace(hour=9, minute=30, second=0), ny.replace(hour=16, minute=0, second=0)
    # Wait 30 min after the open (first prints are noisy); stop 15 min after the close
    if not (open_ + timedelta(minutes=30) <= ny <= close + timedelta(minutes=15)):
        return None
    return min(1.0, (ny - open_).total_seconds() / (close - open_).total_seconds())


def stock_surges(skip, names, now):
    frac = market_open_fraction(now)
    if frac is None:
        return []
    syms = [s for s in names if s not in skip]
    frames = u.stock_history(syms, "2mo")
    today = now.astimezone(pd.Timestamp(0, tz=NY).tz).date()
    out = []
    for sym, df in frames.items():
        if len(df) < 22 or df.index[-1].tz_convert(NY).date() != today:
            continue   # no bar for today (holiday, or halted)
        last, prev, vol = df["Close"].iloc[-1], df["Close"].iloc[-2], df["Volume"].iloc[-1]
        avg = df["Volume"].iloc[-21:-1].mean()
        # Volume so far, scaled to a full day. Floor at 25% so the first hour isn't over-counted.
        pace = vol / (avg * max(frac, 0.25)) if avg > 0 else 0
        change = last / prev - 1
        if change >= THRESHOLD["stocks"] and pace >= VOL_MULTIPLE:
            out.append({"market": "stocks", "symbol": sym, "name": names.get(sym, sym), "price": float(last),
                        "change": float(change), "vol_ratio": float(pace), "dollar_vol": float(vol * last),
                        "time": None, "window": "today"})
    for s in out:    # exact time of the last trade (Yahoo's free data is ~15 min delayed)
        try:
            m = yf.Ticker(s["symbol"]).history(period="1d", interval="1m")
            s["time"], s["price"] = m.index[-1].to_pydatetime(), float(m["Close"].iloc[-1])
        except Exception:
            s["time"] = now
    return out


def surge_card(s, level, earlier_hit=False):
    thin = ("\n⚠️ **Thin trading** (under $10M today): small coins like this are easy to pump and dump."
            if s["market"] == "crypto" and s["dollar_vol"] < 10e6 else "")
    name = f" ({s['name']})" if s["name"] != s["symbol"] else ""
    again = " · still climbing" if level > 1 else ""
    stale = (datetime.now(timezone.utc) - s["time"]).total_seconds() > 30 * 60
    fields = [
        (f"Move ({s['window']})", f"**{cpct(s['change'], 1)}**", True),
        ("Volume", f"**{s['vol_ratio']:.1f}×** normal" + (" (pace for the day)" if s["market"] == "stocks" else ""), True),
        ("Dollar volume", f"${s['dollar_vol'] / 1e6:,.0f}M", True),
    ]
    if s["market"] == "crypto" and (odds := study_odds()):   # the study only covered crypto
        fields.append(odds)
    desc = (f"🕒 Price as of {ts(s['time'])}" + (" · _data delayed_" if stale else "") + thin)
    return card(
        title=f"⚡ Surge{again} · {'Crypto' if s['market'] == 'crypto' else 'S&P 500'} · "
              f"{s['symbol']}{name} @ {price(s['price'])}",
        description=desc, color=GREEN, fields=fields,
        footer="Already happened, not a prediction: big jumps often give some back · one alert per level per day",
    )


def check(state, skip, names, now, dry_run=False):
    """Find surges, skip ones already posted today (unless they climbed another level), post to #signals."""
    seen = state.setdefault("surges", {})
    found = []
    try:
        found += crypto_surges(skip)
    except Exception as e:
        print(f"  crypto surge check failed: {type(e).__name__}")
    try:
        found += stock_surges(skip, names, now)
    except Exception as e:
        print(f"  stock surge check failed: {type(e).__name__}")

    cards = []
    for s in sorted(found, key=lambda s: -s["change"]):
        day = (now.date() if s["market"] == "crypto"
               else now.astimezone(pd.Timestamp(0, tz=NY).tz).date()).isoformat()
        key = f"{s['market']}:{s['symbol']}"
        level = int(s["change"] // THRESHOLD[s["market"]])   # +15% = 1, +30% = 2, ...
        prev = seen.get(key, {})
        if prev.get("day") == day and prev.get("level", 0) >= level:
            continue
        seen[key] = {"day": day, "level": level}
        cards.append(surge_card(s, level if prev.get("day") == day else 1))
        if prev.get("day") != day:      # first surge of the day → the trading desk reviews it
            desk.add_to_inbox(state, {**s, "why": f"⚡ Live surge ({s['window']})"})
    print(f"  surges: {len(found)} found, {len(cards)} new")
    if cards:
        send_cards(cards, dry_run=dry_run, content=f"⚡ **Market surge{'s' * (len(cards) > 1)}** "
                                                   f"(S&P 500 + top 100 coins)")
    # forget old days
    cutoff = (now - timedelta(days=3)).date().isoformat()
    state["surges"] = {k: v for k, v in seen.items() if v["day"] >= cutoff}
    return {k for k, v in state["surges"].items() if v["day"] == now.date().isoformat()}
