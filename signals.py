"""
Strategy Signals
================
Every hour, checks each strategy rule (from signals.yaml) on each symbol, on daily
and hourly prices. When a rule flips from "out" to "in" (BUY) or "in" to "out" (SELL),
it posts a card to Discord and paper-trades it with fake money.
Every Monday it posts a scorecard: how the paper trades did vs simply holding.

Run it:
    .venv/bin/python signals.py              # one check (this is what the cloud runs hourly)
    .venv/bin/python signals.py --dry-run    # print what it would send, change nothing
    .venv/bin/python signals.py --scorecard  # post the scorecard now
    .venv/bin/python signals.py --preview    # post clearly-labeled EXAMPLE cards (to see the style)

These are rules firing, not predictions or advice. See backtest_summary.json for how
each rule did on past data it had never seen.
"""

import argparse
import json
import os
from datetime import datetime, timezone

import pandas as pd
import yaml
import yfinance as yf

from discord_cards import BLUE, GRAY, GREEN, HERE, RED, card, cpct, dot, price, send_cards
from strategies import STRATEGIES, rsi

STATE_FILE = os.path.join(HERE, "signals_state.json")

TIMEFRAMES = {
    "daily": {"interval": "1d", "period": "2y"},     # 2 years: plenty for a 200-day average
    "hourly": {"interval": "1h", "period": "60d"},   # 60 days of hours: enough for 200 bars
}

DISCLAIMER = "Rule firing, not advice · paper-traded with fake money"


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
# Building the cards
# ---------------------------------------------------------------------------

def reason(key, params, df, action):
    """One short line explaining WHY the rule fired, in plain English."""
    p = params
    if key == "range_breakout":
        return (f"Closed above its {p['entry_bars']}-bar high" if action == "BUY"
                else f"Closed below its {p['exit_bars']}-bar low")
    if key == "ma_cross":
        return (f"{p['fast']}-bar average crossed **above** the {p['slow']}-bar average" if action == "BUY"
                else f"{p['fast']}-bar average crossed **below** the {p['slow']}-bar average")
    if key == "rsi_dip":
        r = rsi(df["Close"], p["period"]).iloc[-1]
        return (f"RSI fell to **{r:.0f}** (below {p['buy_below']} = 'oversold')" if action == "BUY"
                else f"RSI recovered to **{r:.0f}** (above {p['sell_above']})")
    return ""


def backtest_fields(summary, tf_name, symbol, name):
    """How this exact rule did in the backtest, on data it had never seen."""
    s = summary.get(tf_name, {}).get(symbol, {})
    r = s.get(name)
    if not r:
        return []
    bh = s.get("buy_hold_test")
    beat = r["test_return"] > bh if bh is not None else None
    verdict = "✅ beat it" if beat else "❌ lost to it"
    wr = r.get("win_rate")
    return [
        ("Backtest return", cpct(r["test_return"]), True),
        ("Buy & hold (same period)", f"{cpct(bh)}\n{verdict}", True),
        ("Trades won", "⚪ n/a" if wr is None else f"{'🟢' if wr >= 0.5 else '🔴'} {wr:.0%}", True),
    ]


def signal_card(sig, summary, now):
    buy = sig["action"] == "BUY"
    fields = [("Strategy", f"{sig['strategy']}\n_{sig['timeframe']} prices_", True),
              ("Why", sig["why"], True)]
    if sig.get("paper") is not None:
        fields.append(("Paper trade result", f"**{cpct(sig['paper'], 1)}** after fees", True))
    fields += backtest_fields(summary, sig["timeframe"], sig["symbol"], sig["strategy"])
    return card(
        title=f"{'🟢 BUY' if buy else '🔴 SELL'}  {sig['symbol']}  @ {price(sig['price'])}",
        color=GREEN if buy else RED,
        fields=fields,
        footer=f"{DISCLAIMER} · backtest = data the rule had never seen",
        timestamp=now.isoformat(),
    )


def scorecard_card(state, cfg, prices, now):
    start = state.get("started", "")[:10]
    fields, beating, total = [], 0, 0
    for tf_name in cfg["timeframes"]:
        bh = [prices[sym] / p - 1 for k, p in state["bh_start"].items()
              for tf, sym in [k.split("|")] if tf == tf_name and sym in prices]
        bh_avg = sum(bh) / len(bh) if bh else 0
        lines = [f"**Buy & hold** (avg): {cpct(bh_avg, 1)}"]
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
            total += 1
            beating += avg > bh_avg
            mark = "✅" if avg > bh_avg else "❌"
            wr = f" · {wins / trades:.0%} won" if trades else ""
            lines.append(f"{mark} **{s['name']}**: {cpct(avg, 1)}  _({trades} trades{wr})_")
        fields.append((f"{tf_name.capitalize()} signals", "\n".join(lines), False))
    return card(
        title="📊 Weekly paper-trading scorecard",
        description=(f"Since **{start}** · fake money · fees included\n"
                     f"**{beating} of {total}** strategy groups are beating buy & hold so far."),
        color=GREEN if total and beating > total / 2 else RED,
        fields=fields,
        footer="✅ = beating buy & hold so far · a few weeks is a small sample: luck dominates",
        timestamp=now.isoformat(),
    )


def startup_card(state, cfg, n_symbols, holding_now, now):
    return card(
        title="📡 Strategy signals are live",
        description=(f"Tracking **{len(state['positions'])} rules**: {len(cfg['strategies'])} strategies × "
                     f"{n_symbols} symbols × {' + '.join(cfg['timeframes'])} prices.\n"
                     "Every 🟢 BUY / 🔴 SELL gets posted here and paper-traded with fake money. "
                     "Scorecard every Monday."),
        color=BLUE,
        fields=[("Rules currently holding", "\n".join(holding_now)[:1024] or "none", False)],
        footer="Rules firing, not advice · most of these rules lost to buy & hold in the backtest",
        timestamp=now.isoformat(),
    )


# ---------------------------------------------------------------------------
# Paper trading (fake money, $1 per rule, just to measure %)
# ---------------------------------------------------------------------------

def paper_buy(acct, px, cost):
    acct["equity"] *= (1 - cost)
    acct["entry_price"] = px


def paper_sell(acct, px, cost):
    entry = acct.pop("entry_price")
    acct["equity"] *= (px / entry) * (1 - cost)
    ret = (px / entry) * (1 - cost) ** 2 - 1
    acct["trades"] += 1
    acct["wins"] += ret > 0
    return ret


def paper_value(acct, px):
    """Current value: if holding, mark the open trade at today's price."""
    if "entry_price" in acct:
        return acct["equity"] * px / acct["entry_price"]
    return acct["equity"]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def load_summary():
    try:
        with open(os.path.join(HERE, "backtest_summary.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def preview(cfg, summary, now):
    """Example cards so you can see the style. Clearly labeled: NOT real signals."""
    examples = [
        {"action": "BUY", "symbol": "SPY", "price": 738.86, "strategy": "Moving-average cross",
         "timeframe": "daily", "why": "50-bar average crossed **above** the 200-bar average"},
        {"action": "SELL", "symbol": "SOL", "price": 72.41, "strategy": "Range breakout",
         "timeframe": "daily", "why": "Closed below its 30-bar low", "paper": 0.042},
    ]
    cards = [signal_card(s, summary, now) for s in examples]
    for c in cards:
        c["title"] = "[EXAMPLE] " + c["title"]
    send_cards(cards, content="👀 **Style preview: these are EXAMPLES, not real signals.**")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print messages, don't send or save")
    ap.add_argument("--scorecard", action="store_true", help="post the scorecard now")
    ap.add_argument("--preview", action="store_true", help="post example cards to see the style")
    args = ap.parse_args()

    with open(os.path.join(HERE, "signals.yaml")) as f:
        cfg = yaml.safe_load(f)
    summary = load_summary()
    now = datetime.now(timezone.utc)

    if args.preview:
        preview(cfg, summary, now)
        return

    state = load_state()
    first_run = not state
    state.setdefault("started", now.isoformat())
    for k in ("positions", "paper", "bh_start"):
        state.setdefault(k, {})

    signals, holding_now, prices = [], [], {}
    for tf_name in cfg["timeframes"]:
        for kind in ("crypto", "stocks"):
            cost = cfg["costs"][kind] / 100
            for symbol in cfg["symbols"].get(kind) or []:
                try:
                    df = get_bars(symbol, kind, tf_name, now)
                except Exception as e:
                    log(f"{tf_name} {symbol}: skipped ({type(e).__name__}: {e})")
                    continue
                px = float(df["Close"].iloc[-1])
                prices[symbol] = px
                state["bh_start"].setdefault(f"{tf_name}|{symbol}", px)

                for key, s in cfg["strategies"].items():
                    pos = int(STRATEGIES[key](df, **s["params"]).iloc[-1])
                    rk = f"{tf_name}|{symbol}|{key}"
                    acct = state["paper"].setdefault(rk, {"equity": 1.0, "trades": 0, "wins": 0})
                    prev = state["positions"].get(rk)

                    if prev is None:
                        # First time we see this rule: just record where it stands, no alert.
                        state["positions"][rk] = pos
                        if pos == 1:
                            paper_buy(acct, px, cost)
                            holding_now.append(f"• {symbol}: {s['name']} ({tf_name})")
                        continue
                    if pos == prev:
                        continue

                    action = "BUY" if pos == 1 else "SELL"
                    sig = {"action": action, "symbol": symbol, "price": px, "strategy": s["name"],
                           "timeframe": tf_name, "why": reason(key, s["params"], df, action)}
                    if action == "BUY":
                        paper_buy(acct, px, cost)
                    elif "entry_price" in acct:
                        sig["paper"] = paper_sell(acct, px, cost)
                    signals.append(sig)
                    state["positions"][rk] = pos

    cards, content = [], None
    if first_run:
        cards.append(startup_card(state, cfg, len(prices), holding_now, now))
    elif signals:
        n = len(signals)
        content = f"📡 **{n} new signal{'s' if n > 1 else ''}**"
        # Sells first (they close paper trades), then buys
        cards += [signal_card(s, summary, now) for s in sorted(signals, key=lambda s: s["action"] != "SELL")]

    last = state.get("last_scorecard")
    due = now.weekday() == 0 and (not last or (now - datetime.fromisoformat(last)).days >= 6)
    if (args.scorecard or (due and not first_run)) and prices:
        cards.append(scorecard_card(state, cfg, prices, now))
        state["last_scorecard"] = now.isoformat()

    log(f"{sum(s['action'] == 'BUY' for s in signals)} buys, {sum(s['action'] == 'SELL' for s in signals)} sells")
    send_cards(cards, args.dry_run, content)
    if not args.dry_run:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=1)


if __name__ == "__main__":
    main()
