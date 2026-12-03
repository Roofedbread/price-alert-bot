"""
Strategy Signals
================
Every hour, checks each strategy rule (from signals.yaml) on each symbol, on daily
and hourly prices. When a rule flips from "out" to "in" (BUY) or "in" to "out" (SELL),
it posts to Discord and paper-trades it with fake money.
Every Monday it posts a scorecard: how the paper trades did vs simply holding.

Run it:
    .venv/bin/python signals.py              # one check (this is what the cloud runs hourly)
    .venv/bin/python signals.py --dry-run    # print what it would send, change nothing
    .venv/bin/python signals.py --scorecard  # post the scorecard now

These are rules firing, not predictions or advice. See backtest_summary.json for how
each rule did on past data it had never seen.
"""

import argparse
import json
import os
from datetime import datetime, timezone

import pandas as pd
import requests
import yaml
import yfinance as yf
from dotenv import load_dotenv

from strategies import STRATEGIES, rsi

HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(HERE, ".env"))
# Signals go to their own channel if that webhook is set, otherwise to the price-alerts channel.
WEBHOOK = (os.getenv("DISCORD_SIGNALS_WEBHOOK_URL", "").strip()
           or os.getenv("DISCORD_WEBHOOK_URL", "").strip())
STATE_FILE = os.path.join(HERE, "signals_state.json")

TIMEFRAMES = {
    "daily": {"interval": "1d", "period": "2y"},     # 2 years: plenty for a 200-day average
    "hourly": {"interval": "1h", "period": "60d"},   # 60 days of hours: enough for 200 bars
}


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def completed_bars(df, kind, tf_name, now):
    """
    Keep only bars that have FINISHED. A half-finished bar can flip a signal back and
    forth during the hour/day, which would mean false alarms.
    """
    idx = df.index
    if tf_name == "hourly":
        ends = idx + pd.Timedelta(hours=1)
    elif kind == "crypto":
        ends = idx + pd.Timedelta(days=1)            # crypto days end at midnight UTC
    else:
        ny = idx.tz_convert("America/New_York")      # stock days end at the 4pm New York close
        ends = (ny.normalize() + pd.Timedelta(hours=16, minutes=15)).tz_convert("UTC")
    return df[ends <= now]


def get_bars(symbol, kind, tf_name, now):
    tf = TIMEFRAMES[tf_name]
    yahoo = f"{symbol}-USD" if kind == "crypto" else symbol
    df = yf.Ticker(yahoo).history(period=tf["period"], interval=tf["interval"], auto_adjust=True)
    if df.empty:
        raise ValueError("no data from Yahoo")
    df.index = df.index.tz_convert("UTC")
    df = df[~df.index.duplicated()].sort_index().dropna(subset=["Close"])
    return completed_bars(df, kind, tf_name, now)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

def fmt(price):
    return f"${price:,.2f}" if price >= 1 else f"${price:.6f}"


def pct(x):
    return "n/a" if x is None else f"{x:+.0%}"


def reason(key, params, df, action):
    """One short line explaining WHY the rule fired, in plain English."""
    p = params
    if key == "range_breakout":
        return (f"closed above its {p['entry_bars']}-bar high" if action == "BUY"
                else f"closed below its {p['exit_bars']}-bar low")
    if key == "ma_cross":
        return (f"{p['fast']}-bar average crossed above the {p['slow']}-bar average" if action == "BUY"
                else f"{p['fast']}-bar average crossed below the {p['slow']}-bar average")
    if key == "rsi_dip":
        r = rsi(df["Close"], p["period"]).iloc[-1]
        return (f"RSI fell to {r:.0f} (below {p['buy_below']}, 'oversold')" if action == "BUY"
                else f"RSI recovered to {r:.0f} (above {p['sell_above']})")
    return ""


def backtest_line(summary, tf_name, symbol, name):
    """How this exact rule did in the backtest, on data it had never seen."""
    s = summary.get(tf_name, {}).get(symbol, {})
    r = s.get(name)
    if not r:
        return ""
    wins = "" if r.get("win_rate") is None else f", {r['win_rate']:.0%} of trades won"
    return (f"backtest (unseen data): {pct(r['test_return'])} vs buy & hold "
            f"{pct(s.get('buy_hold_test'))}{wins}")


def send(lines, dry_run):
    """Post to Discord in chunks (Discord's limit is 2000 characters per message)."""
    if not lines:
        return
    chunks, cur = [], ""
    for line in lines:
        if len(cur) + len(line) + 1 > 1900:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for c in chunks:
        print(c)
        if dry_run or not WEBHOOK:
            continue
        try:
            requests.post(WEBHOOK, json={"content": c}, timeout=10).raise_for_status()
        except requests.RequestException as e:
            log(f"couldn't send to Discord: {type(e).__name__}")  # don't print e: it can contain the URL


# ---------------------------------------------------------------------------
# Paper trading (fake money, $1 per rule, just to measure %)
# ---------------------------------------------------------------------------

def paper_buy(acct, price, cost):
    acct["equity"] *= (1 - cost)
    acct["entry_price"] = price


def paper_sell(acct, price, cost):
    entry = acct.pop("entry_price")
    acct["equity"] *= (price / entry) * (1 - cost)
    ret = (price / entry) * (1 - cost) ** 2 - 1
    acct["trades"] += 1
    acct["wins"] += ret > 0
    return ret


def paper_value(acct, price):
    """Current value: if holding, mark the open trade at today's price."""
    if "entry_price" in acct:
        return acct["equity"] * price / acct["entry_price"]
    return acct["equity"]


# ---------------------------------------------------------------------------
# Scorecard
# ---------------------------------------------------------------------------

def scorecard(state, cfg, prices):
    start = state.get("started", "")[:10]
    lines = [f"📊 **Weekly paper-trading scorecard** (since {start}, fake money, fees included)"]
    for tf_name in cfg["timeframes"]:
        lines.append(f"\n__{tf_name.capitalize()} signals__")
        bh = []
        for sym_key, start_price in state["bh_start"].items():
            tf, sym = sym_key.split("|")
            if tf == tf_name and sym in prices:
                bh.append(prices[sym] / start_price - 1)
        bh_avg = sum(bh) / len(bh) if bh else 0
        lines.append(f"Buy & hold (average of all symbols): **{bh_avg:+.1%}**")
        for key, s in cfg["strategies"].items():
            vals, trades, wins = [], 0, 0
            for rk, acct in state["paper"].items():
                tf, sym, k = rk.split("|")
                if tf == tf_name and k == key and sym in prices:
                    vals.append(paper_value(acct, prices[sym]) - 1)
                    trades += acct["trades"]
                    wins += acct["wins"]
            if not vals:
                continue
            avg = sum(vals) / len(vals)
            mark = "✅" if avg > bh_avg else "❌"
            wr = f", {wins / trades:.0%} won" if trades else ""
            lines.append(f"{mark} {s['name']}: **{avg:+.1%}** ({trades} closed trades{wr})")
    lines.append("\n_✅ = beating buy & hold so far. A few weeks is a small sample: luck dominates._")
    return lines


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print messages, don't send or save")
    ap.add_argument("--scorecard", action="store_true", help="post the scorecard now")
    args = ap.parse_args()

    with open(os.path.join(HERE, "signals.yaml")) as f:
        cfg = yaml.safe_load(f)
    try:
        with open(os.path.join(HERE, "backtest_summary.json")) as f:
            summary = json.load(f)
    except FileNotFoundError:
        summary = {}

    now = datetime.now(timezone.utc)
    state = load_state()
    first_run = not state
    state.setdefault("started", now.isoformat())
    for k in ("positions", "paper", "bh_start"):
        state.setdefault(k, {})

    buys, sells, holding_now, prices = [], [], [], {}
    for tf_name in cfg["timeframes"]:
        for kind in ("crypto", "stocks"):
            cost = cfg["costs"][kind] / 100
            for symbol in cfg["symbols"].get(kind) or []:
                try:
                    df = get_bars(symbol, kind, tf_name, now)
                except Exception as e:
                    log(f"{tf_name} {symbol}: skipped ({type(e).__name__}: {e})")
                    continue
                price = float(df["Close"].iloc[-1])
                prices[symbol] = price
                state["bh_start"].setdefault(f"{tf_name}|{symbol}", price)

                for key, s in cfg["strategies"].items():
                    pos = int(STRATEGIES[key](df, **s["params"]).iloc[-1])
                    rk = f"{tf_name}|{symbol}|{key}"
                    acct = state["paper"].setdefault(rk, {"equity": 1.0, "trades": 0, "wins": 0})
                    prev = state["positions"].get(rk)

                    if prev is None:
                        # First time we see this rule: just record where it stands, no alert.
                        state["positions"][rk] = pos
                        if pos == 1:
                            paper_buy(acct, price, cost)
                            holding_now.append(f"{symbol} ({s['name']}, {tf_name})")
                        continue
                    if pos == prev:
                        continue

                    action = "BUY" if pos == 1 else "SELL"
                    why = reason(key, s["params"], df, action)
                    bt = backtest_line(summary, tf_name, symbol, s["name"])
                    if action == "BUY":
                        paper_buy(acct, price, cost)
                        buys.append(f"🟢 **BUY** {symbol} @ {fmt(price)} · {s['name']} ({tf_name})\n"
                                    f"  ↳ {why}\n  ↳ {bt}")
                    else:
                        ret = paper_sell(acct, price, cost) if "entry_price" in acct else None
                        paper = "" if ret is None else f"\n  ↳ paper trade result: **{ret:+.1%}** after fees"
                        sells.append(f"🔴 **SELL** {symbol} @ {fmt(price)} · {s['name']} ({tf_name})\n"
                                     f"  ↳ {why}{paper}\n  ↳ {bt}")
                    state["positions"][rk] = pos

    lines = []
    if first_run:
        n = len(state["positions"])
        lines.append(f"📡 **Strategy signals are live**: tracking {n} rules "
                     f"({len(cfg['strategies'])} strategies × {len(prices)} symbols × {', '.join(cfg['timeframes'])}).")
        lines.append("Every BUY/SELL from now on gets posted here and paper-traded with fake money. "
                     "Scorecard every Monday.")
        if holding_now:
            lines.append("Rules currently in a position: " + "; ".join(holding_now))
        lines.append("_These are rules firing, not advice. Most of these rules lost to buy & hold in the backtest._")
    elif buys or sells:
        lines.append(f"📡 **Strategy signals** · {now:%a %b %d, %H:%M} UTC · _rules firing, not advice_")
        lines += sells + buys

    last = state.get("last_scorecard")
    due = now.weekday() == 0 and (not last or (now - datetime.fromisoformat(last)).days >= 6)
    if (args.scorecard or (due and not first_run)) and prices:
        lines += [""] + scorecard(state, cfg, prices)
        state["last_scorecard"] = now.isoformat()

    log(f"{len(buys)} buys, {len(sells)} sells")
    send(lines, args.dry_run)
    if not args.dry_run:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=1)


if __name__ == "__main__":
    main()
