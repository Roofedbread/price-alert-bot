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

from datetime import timedelta

from discord_cards import BLUE, HERE, asof, card, cpct, dot, posted_now, price, send_cards, stripe
from signals import log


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


def latest_trade(symbol, kind):
    """The most recent price and its exact time, from Yahoo's 1-minute bars."""
    yahoo = f"{symbol}-USD" if kind == "crypto" else symbol
    m = yf.Ticker(yahoo).history(period="5d", interval="1m")
    if m.empty:
        return None, None
    return float(m["Close"].iloc[-1]), m.index[-1].to_pydatetime() + timedelta(minutes=1)


def facts(symbol, kind):
    df = history(symbol, kind)
    close = df["Close"]
    _, data_time = latest_trade(symbol, kind)   # exact time of the latest price (shown on the card)
    price = close.iloc[-1]
    ma200 = close.rolling(200).mean()
    year_ago = close.index[-1] - pd.DateOffset(years=1)
    high_52w = df["High"][df.index > year_ago].max()
    low_52w = df["Low"][df.index > year_ago].min()
    daily = close.pct_change()
    return {
        "symbol": symbol,
        "price": price,
        "data_time": data_time,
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
    """$1,000 → value now, with 🟢 if it grew and 🔴 if it shrank."""
    return "⚪ n/a" if v is None else f"{dot(v / 1000 - 1)} ${v:,.0f}"


def symbol_card(r):
    """One card per symbol. Stripe: green if up today, red if down."""
    above = r["vs_ma200"] >= 0
    lines = [
        asof(r["data_time"]) if r["data_time"] else "🕒 price time unknown",
        f"**Today:** {cpct(r['chg_1d'], 1)}",
        f"**vs 200-day average:** {cpct(r['vs_ma200'])}  _({'above' if above else 'below'} its long-term trend)_",
        f"**From 52-week high:** {cpct(r['from_high'])}",
        f"**Daily swing:** 〰️ {r['swing']:.1%}  _(typical daily move)_",
        f"**$1,000 invested:** 1y {money(r['v1'])} · 3y {money(r['v3'])} · 5y {money(r['v5'])}",
    ]
    return card(title=f"{r['symbol']}  ·  {price(r['price'])}", description="\n".join(lines),
                color=stripe(r["chg_1d"]))


def build(rows, now):
    # Plain facts worth noticing (no opinions)
    notes = []
    best = max(rows, key=lambda r: r["chg_1d"])
    worst = min(rows, key=lambda r: r["chg_1d"])
    notes.append(f"Biggest move up: **{best['symbol']}** {cpct(best['chg_1d'], 1)}")
    notes.append(f"Biggest move down: **{worst['symbol']}** {cpct(worst['chg_1d'], 1)}")
    for r in rows:
        if r["crossed_ma200"]:
            side = "above" if r["vs_ma200"] >= 0 else "below"
            notes.append(f"{'🟢' if side == 'above' else '🔴'} **{r['symbol']}** crossed {side} its 200-day average")
        if r["new_high"]:
            notes.append(f"🟢 **{r['symbol']}** is at a 52-week high")
        if r["new_low"]:
            notes.append(f"🔴 **{r['symbol']}** is at a 52-week low")
    up = sum(dot(r["chg_1d"]) == "🟢" for r in rows)

    header = card(
        title=f"☀️ Daily market digest · {now:%a %b %d}",
        description=(f"{posted_now()}\n**{up} of {len(rows)}** symbols up today.\n\n**Worth noticing**\n"
                     + "\n".join(notes)),
        color=BLUE,
        footer=("Data, not picks · 🟢 positive / 🔴 negative · past performance doesn't predict the future"),
    )
    return [header] + [symbol_card(r) for r in rows]


# 🔑 The GitHub token cron-job.org uses to start tick.yml expires on this date. When it does, the
# bot stops running. The daily digest reminds you each day of the final week (change this after renewing).
TICK_TOKEN_EXPIRES = "2027-03-03"


def token_reminder(now):
    """A reminder card during the 7 days before the cron-job.org token expires (and after), else None."""
    days = (datetime.fromisoformat(TICK_TOKEN_EXPIRES).date() - now.date()).days
    if days > 7:
        return None
    when = "today" if days == 0 else f"in {days} day{'s' if days != 1 else ''}" if days > 0 else f"{-days} days ago"
    verb = "expired" if days < 0 else "expires"
    return card(title=f"🔑 Your bot's GitHub token {verb} {when} ({TICK_TOKEN_EXPIRES})",
                description=(f"{posted_now()}\n\nWhen it expires, cron-job.org can't start the bot and all alerts stop.\n"
                             "**Fix (5 min):** make a new fine-grained token at github.com/settings/personal-access-tokens "
                             "(only price-alert-bot, Actions: Read and write), paste it into cron-job.org's "
                             "`Authorization: Bearer ...` header, Test run → 204. Then ask Claude to update "
                             "`TICK_TOKEN_EXPIRES` in digest.py."),
                color=0xE67E22, footer="Daily reminder in the final week")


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
        send_cards(build(rows, datetime.now(timezone.utc)), args.dry_run)
    r = token_reminder(datetime.now(timezone.utc))
    if r:
        send_cards([r], args.dry_run)


if __name__ == "__main__":
    main()
