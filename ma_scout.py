"""
📈 MA scout: the trading desk's moving-average crossover strategy. Settings: ma_cross.yaml.

For each symbol, after the daily close:
  1. Download the last `lookback_days` COMPLETED trading days with yfinance (never today's unfinished bar).
  2. Work out the fast (e.g. 20-day) and slow (e.g. 50-day) moving averages.
  3. Look for a REAL crossover between the last two completed days:
       yesterday fast <= slow and today fast > slow  → golden cross → sent to the desk's inbox.
         The reporter, planner and skeptic review it like any other find, and the skeptic can veto it.
         If the desk says BUY, it buys `trade_size` shares on the desk's Alpaca PAPER account.
       yesterday fast >= slow and today fast < slow  → death cross → the desk closes any MA trade it has
         open in that symbol (sells the shares on Alpaca; never short-sells).
  4. Remembers each crossover it handled, so a crossover is only ever acted on once.

The skeptic's "tested edge" check for this strategy is a live backtest of YOUR settings on that
symbol's last 10 years (fees included): it passes only if the crossover beat simply holding the
stock over the most recent 4 years, the part a rule is most likely to resemble going forward.

Runs inside market_scan.py, right before the desk. Facts and rules firing, not advice.

    python ma_scout.py      # check now and print what it sees (no orders, no posts)
"""

import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import yaml
import yfinance as yf

import desk

HERE = os.path.dirname(os.path.abspath(__file__))
NY = ZoneInfo("America/New_York")
FEE = desk.COST["stocks"]


def load_cfg():
    with open(os.path.join(HERE, "ma_cross.yaml")) as f:
        cfg = yaml.safe_load(f)
    cfg["symbols"] = [str(s).upper().replace(".", "-") for s in cfg.get("symbols") or []]
    fast, slow = int(cfg["fast_ma"]), int(cfg["slow_ma"])
    if not 0 < fast < slow:
        raise ValueError("ma_cross.yaml: fast_ma must be smaller than slow_ma")
    if int(cfg["trade_size"]) < 1:
        raise ValueError("ma_cross.yaml: trade_size must be at least 1 share")
    if int(cfg["lookback_days"]) < slow + 1:
        raise ValueError(f"ma_cross.yaml: lookback_days must be at least {slow + 1}")
    return cfg


def completed_bars(sym, days, now=None):
    """Last `days` COMPLETED daily bars. Today's bar is dropped until 16:15 New York time."""
    df = yf.Ticker(sym).history(period=f"{int(days * 1.6) + 10}d", interval="1d", auto_adjust=True)
    if df.empty:
        raise RuntimeError(f"no price data for {sym}")
    df.index = df.index.tz_convert(NY)
    now = (now or datetime.now(timezone.utc)).astimezone(NY)
    if df.index[-1].date() == now.date() and (now.hour, now.minute) < (16, 15):
        df = df.iloc[:-1]
    return df.tail(days)


def find_cross(close, fast, slow):
    """Compare the last two completed days. Returns ('golden' | 'death' | None, details)."""
    f, s = close.rolling(fast).mean(), close.rolling(slow).mean()
    if pd.isna(s.iloc[-2]):
        raise RuntimeError("not enough history for the slow average on two days")
    signal = None
    if f.iloc[-2] <= s.iloc[-2] and f.iloc[-1] > s.iloc[-1]:
        signal = "golden"
    elif f.iloc[-2] >= s.iloc[-2] and f.iloc[-1] < s.iloc[-1]:
        signal = "death"
    return signal, {"day": close.index[-1].date().isoformat(), "close": float(close.iloc[-1]),
                    "fast_prev": float(f.iloc[-2]), "fast_now": float(f.iloc[-1]),
                    "slow_prev": float(s.iloc[-2]), "slow_now": float(s.iloc[-1])}


def tested_edge(sym, fast, slow):
    """Backtest these exact settings on 10 years of this symbol. Returns the skeptic's check: (ok, text)."""
    c = yf.Ticker(sym).history(period="10y", auto_adjust=True)["Close"]
    c = c.iloc[int(len(c) * 0.6) - slow:]       # the most recent ~4 years (plus warm-up for the averages)
    pos = (c.rolling(fast).mean() > c.rolling(slow).mean()).astype(float).shift(1).fillna(0)  # act the next day
    trades = pos.diff().abs().fillna(0)
    strat = float((1 + pos * c.pct_change().fillna(0) - trades * FEE).prod() - 1)
    hold = float(c.iloc[-1] / c.iloc[slow] - 1)
    years = round((c.index[-1] - c.index[slow]).days / 365)
    text = (f"Tested {fast}/{slow} crossover on {sym}, last {years} years (fees in): "
            f"**{strat:+.0%}** vs **{hold:+.0%}** just holding")
    if strat > hold:
        return True, text + ": the rule beat holding"
    return False, text + ": the rule did **worse than holding**"


def company_name(sym):
    try:
        return yf.Ticker(sym).info.get("shortName") or sym
    except Exception:
        return sym


def check(state, now, dry_run=False):
    """Find crossovers; golden → desk inbox, death → close the desk's MA trades. Returns exit cards."""
    cfg = load_cfg()
    fast, slow, qty = int(cfg["fast_ma"]), int(cfg["slow_ma"]), int(cfg["trade_size"])
    memory = state.setdefault("ma_scout", {})
    cards = []
    for sym in cfg["symbols"]:
        try:
            df = completed_bars(sym, int(cfg["lookback_days"]), now)
            signal, d = find_cross(df["Close"], fast, slow)
        except Exception as e:
            print(f"  ma scout: {sym} skipped ({type(e).__name__}: {e})")
            continue
        side = "above" if d["fast_now"] > d["slow_now"] else "below"
        print(f"  ma scout: {sym} {d['day']} close {d['close']:.2f} · {fast}d {d['fast_now']:.2f} "
              f"{side} {slow}d {d['slow_now']:.2f} · {signal or 'no crossover'}")
        if not signal or memory.get(sym) == f"{d['day']}:{signal}":
            continue
        if signal == "golden":
            vol = df["Volume"]
            desk.add_to_inbox(state, {
                "market": "stocks", "symbol": sym, "name": company_name(sym),
                "price": d["close"], "change": d["close"] / float(df["Close"].iloc[-2]) - 1,
                "vol_ratio": float(vol.iloc[-1] / vol.iloc[-21:-1].mean()),
                "dollar_vol": float(vol.iloc[-1]) * d["close"],
                "why": f"📈 {fast}/{slow}-day MA golden cross on {d['day']} ({fast}-day "
                       f"{d['fast_prev']:.2f}→{d['fast_now']:.2f} crossed above {slow}-day {d['slow_now']:.2f})",
                "strategy": "ma_cross", "shares": qty, "edge": tested_edge(sym, fast, slow)})
        else:
            cards += desk.close_ma(state.setdefault("desk", {}), sym, d["close"], now, qty, dry_run,
                                   f"{fast}/{slow}-day death cross on {d['day']}")
        if not dry_run:
            memory[sym] = f"{d['day']}:{signal}"
    return cards


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(os.path.join(HERE, ".env"))
    st = {}
    check(st, datetime.now(timezone.utc), dry_run=True)
    for c in st.get("desk", {}).get("inbox", []):
        print("  → would send to the desk:", c["why"], "·", c["edge"][1])
