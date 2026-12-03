"""
Daily Market Digest
===================
Once a day, posts plain facts about each symbol in signals.yaml to Discord:
price, 1-day change, long-term trend, distance from the 52-week high,
how much it typically swings, and what $1,000 invested 1/3/5 years ago is worth now.

Data, not picks: it shows the same for every symbol and recommends nothing.

Run it:
    .venv/bin/python digest.py            # post to Discord
    .venv/bin/python digest.py --dry-run  # just print it
"""

import argparse
import os
from datetime import datetime, timezone

import pandas as pd
import yaml
import yfinance as yf

from signals import HERE, fmt, log, send


def history(symbol, kind):
    yahoo = f"{symbol}-USD" if kind == "crypto" else symbol
    df = yf.Ticker(yahoo).history(period="6y", interval="1d", auto_adjust=True)
    if df.empty:
        raise ValueError("no data from Yahoo")
    df.index = df.index.tz_convert("UTC")
    return df[~df.index.duplicated()].sort_index().dropna(subset=["Close"])


def value_of_1000(close, years):
    """What $1,000 invested `years` ago (at that day's close) is worth now. None if too new."""
    start = close.index[-1] - pd.DateOffset(years=years)
    past = close[close.index <= start]
    if past.empty:
        return None
    return 1000 * close.iloc[-1] / past.iloc[-1]


def facts(symbol, kind):
    df = history(symbol, kind)
    close = df["Close"]
    price = close.iloc[-1]
    ma200 = close.rolling(200).mean()
    year_ago = close.index[-1] - pd.DateOffset(years=1)
    high_52w = df["High"][df.index > year_ago].max()
    low_52w = df["Low"][df.index > year_ago].min()
    daily = close.pct_change()
    return {
        "symbol": symbol,
        "price": price,
        "chg_1d": close.iloc[-1] / close.iloc[-2] - 1,
        "vs_ma200": price / ma200.iloc[-1] - 1,
        # Did it cross its 200-day average since the previous bar?
        "crossed_ma200": (close.iloc[-2] > ma200.iloc[-2]) != (price > ma200.iloc[-1]),
        "from_high": price / high_52w - 1,
        "new_high": price >= high_52w * 0.999,
        "new_low": price <= low_52w * 1.001,
        "swing": daily.tail(30).std(),            # typical daily move over the last 30 days
        "v1": value_of_1000(close, 1),
        "v3": value_of_1000(close, 3),
        "v5": value_of_1000(close, 5),
    }


def money(v):
    return "n/a" if v is None else f"${v:,.0f}"


def build(rows, now):
    lines = [f"☀️ **Daily market digest** · {now:%a %b %d} · _data, not picks_"]

    # Table 1: today's snapshot (code block = lined-up columns in Discord)
    t = ["SYMBOL        PRICE     1D   vs 200-DAY   FROM 52W HIGH  DAILY SWING"]
    for r in rows:
        trend = f"{'▲' if r['vs_ma200'] >= 0 else '▼'} {r['vs_ma200']:+.0%}"
        t.append(f"{r['symbol']:<6} {fmt(r['price']):>12} {r['chg_1d']:>+6.1%}   {trend:>8}   "
                 f"{r['from_high']:>+11.0%}   {r['swing']:>9.1%}")
    lines.append("```\n" + "\n".join(t) + "\n```")

    # Table 2: buy & hold reality check
    t = ["$1,000 invested...   1 yr ago   3 yrs ago   5 yrs ago"]
    for r in rows:
        t.append(f"{r['symbol']:<18} {money(r['v1']):>10} {money(r['v3']):>11} {money(r['v5']):>11}")
    lines.append("```\n" + "\n".join(t) + "\n```")

    # Plain facts worth noticing (no opinions)
    notes = []
    best = max(rows, key=lambda r: r["chg_1d"])
    worst = min(rows, key=lambda r: r["chg_1d"])
    notes.append(f"Biggest 1-day move up: **{best['symbol']}** {best['chg_1d']:+.1%}. "
                 f"Down: **{worst['symbol']}** {worst['chg_1d']:+.1%}")
    for r in rows:
        if r["crossed_ma200"]:
            side = "above" if r["vs_ma200"] >= 0 else "below"
            notes.append(f"**{r['symbol']}** crossed {side} its 200-day average")
        if r["new_high"]:
            notes.append(f"**{r['symbol']}** is at a 52-week high")
        if r["new_low"]:
            notes.append(f"**{r['symbol']}** is at a 52-week low")
    lines.append("**Worth noticing:**\n" + "\n".join(f"• {n}" for n in notes))

    lines.append("_vs 200-day = price vs its 200-day average (a common long-term trend gauge). "
                 "Daily swing = typical daily move over the last 30 days: higher means a bumpier ride. "
                 "Past performance doesn't predict the future._")
    return lines


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    with open(os.path.join(HERE, "signals.yaml")) as f:
        cfg = yaml.safe_load(f)

    rows = []
    for kind in ("crypto", "stocks"):
        for symbol in cfg["symbols"].get(kind) or []:
            try:
                rows.append(facts(symbol, kind))
            except Exception as e:
                log(f"{symbol}: skipped ({type(e).__name__}: {e})")
    if rows:
        send(build(rows, datetime.now(timezone.utc)), args.dry_run)


if __name__ == "__main__":
    main()
