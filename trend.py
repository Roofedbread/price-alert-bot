"""
🔄 Market trend alert → #signals. Called by market_scan.py every 30 minutes.

Posts ONE card when Bitcoin flips between above and below its 200-day average. In every study we ran,
this was the switch that mattered most:
  - desk study (5 years): crypto breakouts made +1.5% a trade with BTC above its 200-day, -1.1% below
  - CoinGecko study (6 months): the average coin made +3.0% over 10 days in the up months, -6.9% in the down ones

To avoid pinging on every wiggle, it uses COMPLETED daily closes only (Coinbase days end at 00:00 UTC)
and needs 2 closes in a row on the new side before it calls a flip. That costs about a day of delay.
It fires rarely: a few times a year. A flip is a fact about the trend, not a prediction.
"""

from datetime import datetime, timezone

import requests

import universe as u
from discord_cards import GREEN, RED, card, price, send_cards, ts

MA_DAYS = 200
CONFIRM = 2        # daily closes in a row on the new side before we call it a flip


def btc_daily():
    """Completed daily closes for BTC-USD from Coinbase (oldest first): [(date, close), ...]."""
    rows = requests.get("https://api.exchange.coinbase.com/products/BTC-USD/candles",
                        params={"granularity": 86400}, headers=u.HEADERS, timeout=30).json()
    rows = sorted(rows)                                    # [time, low, high, open, close, volume]
    today = datetime.now(timezone.utc).date()
    out = [(datetime.fromtimestamp(r[0], timezone.utc).date(), r[4]) for r in rows]
    return [x for x in out if x[0] < today]                # drop today's unfinished candle


def sides(closes):
    """For each day with a full 200-day history: (date, close, average, 'above'/'below')."""
    out = []
    for i in range(MA_DAYS - 1, len(closes)):
        ma = sum(c for _, c in closes[i - MA_DAYS + 1:i + 1]) / MA_DAYS
        d, c = closes[i]
        out.append((d, c, ma, "above" if c > ma else "below"))
    return out


def confirmed_side(days):
    """The side the last CONFIRM closes agree on, or None if they disagree (no confirmed change yet)."""
    last = {s for *_, s in days[-CONFIRM:]}
    return last.pop() if len(last) == 1 else None


def flip_card(side, days, prev_since):
    d, close, ma, _ = days[-1]
    gap = close / ma - 1
    up = side == "above"
    since = f" (it had been {'below' if up else 'above'} since {prev_since})" if prev_since else ""
    meaning = (
        "In testing, this is when **buying breakouts worked**: crypto breakouts averaged **+1.5% a trade** "
        "with Bitcoin above its 200-day (5-year desk study), and the average coin made +3.0% over 10 days "
        "in the up months of the CoinGecko study."
        if up else
        "In testing, this is when **most long ideas lost**: crypto breakouts averaged **-1.1% a trade** with "
        "Bitcoin below its 200-day (5-year desk study), and the average coin lost -6.9% over 10 days in the "
        "down months of the CoinGecko study."
    )
    desk_note = ("🗂️ The trading desk's mood rule now **allows** crypto BUYs again (other checks still apply)."
                 if up else
                 "🗂️ The trading desk's mood rule now **blocks** new crypto BUYs until Bitcoin is back above.")
    return card(
        title=f"🔄 Trend flip: Bitcoin is now {'ABOVE' if up else 'BELOW'} its 200-day average",
        description=f"🕒 Based on the daily close of {ts(datetime.combine(d, datetime.max.time(), timezone.utc))}{since}\n\n"
                    f"{meaning}\n\n{desk_note}",
        color=GREEN if up else RED,
        fields=[("BTC daily close", price(close), True),
                ("200-day average", price(ma), True),
                ("Gap", f"{'🟢' if up else '🔴'} {gap:+.1%}", True)],
        footer=f"Confirmed by {CONFIRM} daily closes in a row · a fact about the trend, not a prediction",
    )


def status_card(side, days, since):
    """One-time 'watch is on' card the first time this runs, so you know it works."""
    d, close, ma, _ = days[-1]
    gap = close / ma - 1
    return card(
        title=f"🔄 Trend watch is on: Bitcoin is {side.upper()} its 200-day average",
        description=f"🕒 Based on the daily close of {ts(datetime.combine(d, datetime.max.time(), timezone.utc))}\n"
                    f"On this side since **{since}**. You'll get one card when that flips "
                    f"(after {CONFIRM} daily closes in a row on the other side).",
        color=GREEN if side == "above" else RED,
        fields=[("BTC daily close", price(close), True),
                ("200-day average", price(ma), True),
                ("Gap", f"{'🟢' if side == 'above' else '🔴'} {gap:+.1%}", True)],
        footer="Posted once to confirm the alert is running",
    )


def check(state, dry_run=False):
    """Compare today's confirmed side with the remembered one; post a card on a flip."""
    try:
        days = sides(btc_daily())
    except Exception as e:
        print(f"  trend check failed ({type(e).__name__})")
        return
    if len(days) < CONFIRM:
        print("  trend: not enough history")
        return
    side = confirmed_side(days)
    mem = state.get("btc_trend")
    if mem is None:                                        # first run: remember it and say hello
        cur = days[-1][3]
        since = next((d for d, *_, s in reversed(days) if s != cur), None)
        since_txt = "over 100 days" if since is None else str(since)
        state["btc_trend"] = {"side": cur, "since": since_txt}
        send_cards([status_card(cur, days, since_txt)], dry_run=dry_run)
        print(f"  trend: watch started, BTC {cur} its 200-day since {since_txt}")
        return
    if side and side != mem["side"]:
        send_cards([flip_card(side, days, mem.get("since"))], dry_run=dry_run,
                   content="🔄 **Market trend flip**")
        state["btc_trend"] = {"side": side, "since": str(days[-CONFIRM][0])}
        print(f"  trend: FLIP to {side}")
    else:
        d, c, ma, _ = days[-1]
        print(f"  trend: BTC {mem['side']} its 200-day ({c / ma - 1:+.1%}), no flip")
