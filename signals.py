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

from discord_cards import (BLUE, GRAY, GREEN, HERE, PURPLE, RED, SCANNER_WEBHOOK, asof, card,
                           cpct, dot, price, send_cards)
from scanners import breakout_with_volume
from strategies import STRATEGIES, rsi

# How long to follow each high-volume breakout before scoring it (matches the study's 10 bars)
SCANNER_FOLLOW_DAYS = {"crypto": 10, "stocks": 14}   # 10 trading days ≈ 14 calendar days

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
    # Yahoo keeps revising a bar for a few minutes after it closes. Wait 10 minutes so we
    # only ever judge final numbers (otherwise a rule can flip BUY -> SELL on a revision).
    return df[ends + pd.Timedelta(minutes=10) <= now]


def bar_end(start, kind, tf_name):
    """The exact moment a bar's closing price was set (shown on every card)."""
    if tf_name == "hourly":
        return start + pd.Timedelta(hours=1)
    if kind == "crypto":
        return start + pd.Timedelta(days=1)
    ny = start.tz_convert("America/New_York")
    return (ny.normalize() + pd.Timedelta(hours=16)).tz_convert("UTC")   # 4pm New York close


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


def scanner_odds(scan):
    """The tested odds for high-volume breakouts, as short colored text."""
    s = scan.get("breakout_vol")
    if not s:
        return "no test results yet"
    return (f"jump up {dot(s['up'] - 0.10)} **{s['up']:.0%}** vs 10% normal "
            f"(recent years {dot(s['test_up'] - 0.10)} {s['test_up']:.0%})")


def signal_card(sig, summary, now, scan=None):
    buy = sig["action"] == "BUY"
    fields = [("Strategy", f"{sig['strategy']}\n_{sig['timeframe']} prices_", True),
              ("Why", sig["why"], True)]
    if sig.get("paper") is not None:
        fields.append(("Paper trade result", f"**{cpct(sig['paper'], 1)}** after fees", True))
    fields += backtest_fields(summary, sig["timeframe"], sig["symbol"], sig["strategy"])
    if sig.get("vol_ratio"):
        # Badge: this breakout also happened on unusually high volume
        fields.append(("📢 High-volume breakout",
                       f"**{sig['vol_ratio']:.1f}×** normal volume · {scanner_odds(scan or {})}\n"
                       "_tested edge is weak and faded recently_", False))
    return card(
        title=f"{'🟢 BUY' if buy else '🔴 SELL'}  {sig['symbol']}  @ {price(sig['price'])}",
        description=asof(sig["data_time"], "Price from the bar that closed") if sig.get("data_time") else "",
        color=GREEN if buy else RED,
        fields=fields,
        footer=f"{DISCLAIMER} · backtest = data the rule had never seen",
        timestamp=now.isoformat(),
    )


def scorecard_card(state, cfg, prices, now, as_of=None):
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
        description=((asof(as_of, "Latest prices as of") + "\n" if as_of else "") +
                     f"Since **{start}** · fake money · fees included\n"
                     f"**{beating} of {total}** strategy groups are beating buy & hold so far."),
        color=GREEN if total and beating > total / 2 else RED,
        fields=fields,
        footer="✅ = beating buy & hold so far · a few weeks is a small sample: luck dominates",
        timestamp=now.isoformat(),
    )


def scanner_card(ev, scan, now):
    """#scanner: a high-volume breakout that did NOT trigger a strategy signal."""
    s = scan.get("breakout_vol", {})
    fields = [
        ("What happened", f"Closed above its 30-day high on **{ev['vol_ratio']:.1f}×** normal volume", False),
        ("Past odds of a jump (next 10 days)",
         f"{dot(s.get('up', 0.1) - 0.10)} **{s.get('up', 0):.0%}** vs 10% normal", True),
        ("Recent years only",
         f"{dot(s.get('test_up', 0.1) - 0.10)} **{s.get('test_up', 0):.0%}** vs 10% normal", True),
        ("Past odds of a big drop", f"{dot(0.10 - s.get('down', 0.1))} **{s.get('down', 0):.0%}** vs 10% normal", True),
        ("Verdict from testing", s.get("verdict_text", "not tested"), False),
    ]
    return card(
        title=f"📢 High-volume breakout · {ev['symbol']} @ {price(ev['price'])}",
        description=asof(ev["data_time"], "Price from the day that closed") if ev.get("data_time") else "",
        color=PURPLE, fields=fields,
        footer="Unusual activity, not a prediction · I'll track what it does over the next 10 days",
        timestamp=now.isoformat(),
    )


def scanner_scorecard_card(state, now, as_of=None):
    """#scanner weekly: how did past high-volume breakouts actually turn out?"""
    done = [e for e in state.get("scanner_events", []) if "result" in e]
    waiting = sum("result" not in e for e in state.get("scanner_events", []))
    if done:
        avg = sum(e["result"] for e in done) / len(done)
        ups = sum(e["result"] > 0 for e in done)
        best = max(done, key=lambda e: e["result"])
        worst = min(done, key=lambda e: e["result"])
        desc = (f"**{len(done)}** breakouts finished their 10-day follow-up.\n"
                f"Average move after: **{cpct(avg, 1)}** · went up: **{ups} of {len(done)}**\n"
                f"Best: {best['symbol']} {cpct(best['result'], 1)} · Worst: {worst['symbol']} {cpct(worst['result'], 1)}")
        color = GREEN if avg > 0 else RED
    else:
        desc = "No breakouts have finished their 10-day follow-up yet."
        color = GRAY
    desc += f"\n_{waiting} still being followed._"
    if as_of:
        desc = asof(as_of, "Latest prices as of") + "\n" + desc
    return card(title="📊 Weekly scanner scorecard", description=desc, color=color,
                footer="Live results, so a small sample · not a prediction", timestamp=now.isoformat())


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


def load_json(name):
    try:
        with open(os.path.join(HERE, name)) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def load_summary():
    return load_json("backtest_summary.json")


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
    scan = load_json("scanner_summary.json")
    now = datetime.now(timezone.utc)

    if args.preview:
        preview(cfg, summary, now)
        return

    state = load_state()
    first_run = not state
    state.setdefault("started", now.isoformat())
    for k in ("positions", "paper", "bh_start", "last_bar"):
        state.setdefault(k, {})
    scanner_first = "scanner_seen" not in state   # first scanner run: note what's there, don't alert
    state.setdefault("scanner_seen", {})           # symbol -> last daily bar we already handled
    state.setdefault("scanner_events", [])         # every high-volume breakout, followed for 10 days

    signals, holding_now, prices, scanner_cards = [], [], {}, []
    price_times = {}   # symbol -> exact time of the price we used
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
                data_time = bar_end(df.index[-1], kind, tf_name).isoformat()   # when this price was set
                prices[symbol] = px
                price_times[symbol] = data_time
                state["bh_start"].setdefault(f"{tf_name}|{symbol}", px)

                # Judge each bar only ONCE. If the newest finished bar is the same one we
                # already judged last run, there's nothing new, so skip the rules.
                bar_key, newest = f"{tf_name}|{symbol}", df.index[-1].isoformat()
                new_bar = state["last_bar"].get(bar_key) != newest
                state["last_bar"][bar_key] = newest

                for key, s in (cfg["strategies"].items() if new_bar else []):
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
                           "timeframe": tf_name, "why": reason(key, s["params"], df, action),
                           "data_time": data_time}
                    if action == "BUY":
                        paper_buy(acct, px, cost)
                    elif "entry_price" in acct:
                        sig["paper"] = paper_sell(acct, px, cost)
                    signals.append(sig)
                    state["positions"][rk] = pos

                # --- Scanner: high-volume breakout (daily bars only, as tested) ---
                if tf_name == "daily":
                    bar = df.index[-1].isoformat()
                    if breakout_with_volume(df).iloc[-1] and state["scanner_seen"].get(symbol) != bar:
                        state["scanner_seen"][symbol] = bar
                        avg_vol = df["Volume"].rolling(20).mean().shift(1).iloc[-1]
                        ev = {"symbol": symbol, "kind": kind, "time": now.isoformat(), "price": px,
                              "vol_ratio": float(df["Volume"].iloc[-1] / avg_vol), "data_time": data_time}
                        state["scanner_events"].append(ev)
                        if not scanner_first:
                            # Already announced in #signals as a range-breakout BUY? Then badge it there
                            # instead of posting it twice.
                            twin = next((s for s in signals if s["symbol"] == symbol and s["action"] == "BUY"
                                         and s["timeframe"] == "daily" and s["strategy"] == "Range breakout"), None)
                            if twin:
                                twin["vol_ratio"] = ev["vol_ratio"]
                            else:
                                scanner_cards.append(scanner_card(ev, scan, now))

    # Score scanner events whose 10-day follow-up is over (using the latest price)
    for ev in state["scanner_events"]:
        if "result" not in ev and ev["symbol"] in prices:
            age = (now - datetime.fromisoformat(ev["time"])).days
            if age >= SCANNER_FOLLOW_DAYS[ev["kind"]]:
                ev["result"] = prices[ev["symbol"]] / ev["price"] - 1

    cards, content = [], None
    if first_run:
        cards.append(startup_card(state, cfg, len(prices), holding_now, now))
    elif signals:
        n = len(signals)
        content = f"📡 **{n} new signal{'s' if n > 1 else ''}**"
        # Sells first (they close paper trades), then buys
        cards += [signal_card(s, summary, now, scan)
                  for s in sorted(signals, key=lambda s: s["action"] != "SELL")]

    last = state.get("last_scorecard")
    due = now.weekday() == 0 and (not last or (now - datetime.fromisoformat(last)).days >= 6)
    if (args.scorecard or (due and not first_run)) and prices:
        latest = max(price_times.values()) if price_times else None
        cards.append(scorecard_card(state, cfg, prices, now, latest))
        scanner_cards.append(scanner_scorecard_card(state, now, latest))
        state["last_scorecard"] = now.isoformat()

    log(f"{sum(s['action'] == 'BUY' for s in signals)} buys, {sum(s['action'] == 'SELL' for s in signals)} sells, "
        f"{sum(c['title'].startswith('📢') for c in scanner_cards)} scanner alerts")
    send_cards(cards, args.dry_run, content)
    send_cards(scanner_cards, args.dry_run, webhook=SCANNER_WEBHOOK)   # #scanner only
    if not args.dry_run:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=1)


if __name__ == "__main__":
    main()
