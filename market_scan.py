"""
Whole-market scanner: S&P 500 + the 100 most-traded Coinbase coins. Runs every 30 minutes.

Every run:
  0. LIVE SURGES → #signals (surges.py): stocks up 7%+ today / coins up 15%+ in 24h, on 2× volume.
  0b. TREND FLIP → #signals (trend.py): one card when Bitcoin closes 2 days in a row on the other side of its 200-day average.

Once each market's day has closed (crypto: midnight UTC, stocks: 4pm New York):
  1. HITS: coins/stocks that closed at a new 52-week high or 30-day high on 2×+ normal volume.
     Up to 5 cards, ranked by volume surge. Every card shows how that pattern did in testing
     (market_scan_summary.json, from strategy-lab/market_study.py).
     Crypto hits go to #signals (the only pattern with a tested edge); stock hits go to #scanner.
  2. After the US close: a DAILY SUMMARY: top gainers, losers and volume surges in each market,
     plus how hits from ~2 weeks ago actually turned out.

Your 8 watchlist symbols are skipped here: signals.py already covers them, so nothing repeats.
These are unusual-activity facts, not advice or predictions.

    python market_scan.py              # normal run (posts only days not judged yet)
    python market_scan.py --dry-run    # print the cards instead of sending
    python market_scan.py --force      # re-judge the latest day even if already done (testing)
"""

import argparse
import json
import os
from datetime import datetime, timezone

import pandas as pd
import yaml

import scanners as sc
import desk
import ma_scout
import surges
import trend
import universe as u
from discord_cards import (GRAY, GREEN, PURPLE, RED, SCANNER_WEBHOOK, WEBHOOK, card, cpct, dot,
                           posted_now, price, send_cards, ts)

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "market_state.json")
MAX_HIT_CARDS = 5       # per market per day (the rest are listed in the summary)
FOLLOW_DAYS = 10        # trading days (stocks) / days (crypto) to follow each hit
MIN_DOLLAR_VOL = {"stocks": 5e6, "crypto": 1e6}   # skip ultra-thin trading days (avoids junk spikes)
LABEL = {"stocks": "S&P 500", "crypto": "Crypto"}


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def watchlist():
    with open(os.path.join(HERE, "signals.yaml")) as f:
        return set(sum(yaml.safe_load(f)["symbols"].values(), []))


def day_end(day, market):
    """When that daily bar closed (UTC)."""
    if market == "crypto":
        return day + pd.Timedelta(days=1)
    ny = day.tz_convert("America/New_York").normalize() + pd.Timedelta(hours=16)
    return ny.tz_convert("UTC")


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def load_market(market, skip):
    if market == "stocks":
        info = u.sp500()
        names = dict(zip(info.symbol, info.name))
        syms = [s for s in info.symbol if s not in skip]
        frames = u.stock_history(syms, "2y")
    else:
        syms = [s for s in u.top_crypto(100).symbol if s not in skip]
        names = {}
        frames = {}
        for s in syms:
            try:
                df = u.crypto_history(s, days=420)
            except Exception as e:
                print(f"  skipped {s}: {type(e).__name__}")
                continue
            if df is not None and len(df) > 40:
                frames[s] = df
    frames = {s: u.completed_days(df, market) for s, df in frames.items()}
    return {s: df for s, df in frames.items() if len(df) > 40}, names


def watchlist_coin_hits(day):
    """Breakouts on the watchlist's own coins (BTC, ETH...). They're left out of the scan so they don't
    post twice (#signals covers them), but the desk should still review them. Desk only, no scanner card."""
    with open(os.path.join(HERE, "signals.yaml")) as f:
        coins = yaml.safe_load(f)["symbols"].get("crypto") or []
    frames = {}
    for s in coins:
        try:
            df = u.completed_days(u.crypto_history(s, days=420), "crypto")
            if len(df) > 40:
                frames[s] = df
        except Exception as e:
            print(f"  watchlist {s} skipped: {type(e).__name__}")
    t = day_facts(frames, day, "crypto", {}) if frames else pd.DataFrame()
    return t[t["hit"]] if not t.empty else t


def latest_day(frames):
    """The most recent finished day that most symbols have (ignores a few stragglers)."""
    days = pd.Series([df.index[-1] for df in frames.values()])
    return days.mode().iloc[0]


def day_facts(frames, day, market, names):
    """One row per symbol for `day`: change, volume surge, and which patterns fired."""
    bars = 365 if market == "crypto" else 252
    rows = []
    for s, df in frames.items():
        if df.index[-1] != day or len(df) < 25:
            continue
        hi52 = sc.high52_with_volume(df, bars=bars).iloc[-1]
        brk = sc.breakout_with_volume(df, bars=30).iloc[-1]
        vr = sc.volume_ratio(df).iloc[-1]
        last, prev = df["Close"].iloc[-1], df["Close"].iloc[-2]
        rows.append({
            "symbol": s, "name": names.get(s, s), "price": float(last),
            "change": float(last / prev - 1), "vol_ratio": float(vr) if vr == vr else None,
            "dollar_vol": float(df["Volume"].iloc[-1] * last),
            "high52": bool(hi52), "breakout": bool(brk),
            "from_30d_high": float(last / df["High"].iloc[-31:-1].max() - 1),
        })
    t = pd.DataFrame(rows)
    if t.empty:
        return t
    t["liquid"] = t["dollar_vol"] >= MIN_DOLLAR_VOL[market]
    t["hit"] = (t["high52"] | t["breakout"]) & t["liquid"]
    return t


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------

def odds_fields(stats):
    """The tested odds for one pattern in one market, as card fields."""
    if not stats:
        return [("Tested odds", "not tested", False)]
    up, tu, dn = stats.get("up") or 0, stats.get("test_up") or 0, stats.get("down") or 0
    return [
        ("Past odds of a jump (next 10 days)", f"{dot(up - 0.10)} **{up:.0%}** vs 10% normal", True),
        ("Recent years only", f"{dot(tu - 0.10)} **{tu:.0%}** vs 10% normal", True),
        ("Past odds of a big drop", f"{dot(0.10 - dn)} **{dn:.0%}** vs 10% normal", True),
        ("Verdict from testing", f"{stats.get('verdict_text', '?')} "
                                 f"_({stats.get('events', 0):,} past events)_", False),
    ]


def due_day(market, now):
    """The most recent day that should have closed + settled by now (cheap, no download)."""
    if market == "crypto":
        return ((now - pd.Timedelta(minutes=10)).date() - pd.Timedelta(days=1)).isoformat()
    ny = pd.Timestamp(now).tz_convert("America/New_York") - pd.Timedelta(hours=16, minutes=10)
    while ny.weekday() >= 5:
        ny -= pd.Timedelta(days=1)
    return ny.date().isoformat()


def hit_card(row, market, end, summary, surged=False):
    kind = "high52_vol" if row["high52"] else "breakout_vol"
    what = ("New **52-week high**" if row["high52"] else "Closed above its **30-day high**")
    name = f" ({row['name']})" if row["name"] != row["symbol"] else ""
    thin = ("\n⚠️ **Thin trading** (under $10M today): small coins like this are easy to pump and dump."
            if market == "crypto" and row["dollar_vol"] < 10e6 else "")
    fields = [
        ("What happened", f"{what} on **{row['vol_ratio']:.1f}×** normal volume", False),
        ("Day change", cpct(row["change"], 1), True),
        ("Dollar volume", f"${row['dollar_vol'] / 1e6:,.0f}M", True),
    ] + odds_fields(summary.get(kind, {}).get(market))
    return card(
        title=f"🔭 {LABEL[market]} · {row['symbol']}{name} @ {price(row['price'])}",
        description=f"🕒 Price from the day that closed {ts(end)}" + thin
                    + ("\n⚡ _It also got a live surge alert during that day._" if surged else ""),
        color=PURPLE, fields=fields,
        footer="Whole-market scan · unusual activity, not a prediction · tracked for 10 days",
    )


def movers_text(t, col, n=5, ascending=False, fmt=None):
    rows = t.sort_values(col, ascending=ascending).head(n)
    return "\n".join(f"`{r.symbol:<6}` {fmt(r)}" for r in rows.itertuples()) or "–"


def summary_card(market, t, end, extra_hits):
    liquid = t[t["liquid"]]
    ups, downs = (liquid["change"] > 0).sum(), (liquid["change"] < 0).sum()
    desc = (f"🕒 Prices from the day that closed {ts(end)}\n"
            f"**{len(liquid)}** {'stocks' if market == 'stocks' else 'coins'} traded · "
            f"🟢 {ups} up · 🔴 {downs} down · 🔭 **{int(t['hit'].sum())}** hit{'s' * (int(t['hit'].sum()) != 1)}")
    fields = [
        ("Top gainers", movers_text(liquid, "change", fmt=lambda r: cpct(r.change, 1)), True),
        ("Top losers", movers_text(liquid, "change", ascending=True, fmt=lambda r: cpct(r.change, 1)), True),
        ("Volume surges", movers_text(liquid.dropna(subset=["vol_ratio"]), "vol_ratio",
                                      fmt=lambda r: f"**{r.vol_ratio:.1f}×** {dot(r.change)}"), True),
    ]
    if extra_hits:
        fields.append(("More hits (no card)", ", ".join(extra_hits)[:1000], False))
    color = GREEN if ups > downs else RED if downs > ups else GRAY
    return card(title=f"📋 Daily market summary · {LABEL[market]}", description=desc, color=color,
                fields=fields, footer="Facts only · biggest moves among liquid symbols")


def followup_card(done, now):
    avg = sum(h["result"] for h in done) / len(done)
    ups = sum(h["result"] > 0 for h in done)
    best = max(done, key=lambda h: h["result"])
    worst = min(done, key=lambda h: h["result"])
    lines = "\n".join(f"`{h['symbol']:<6}` {cpct(h['result'], 1)} _(hit {h['day'][:10]})_"
                      for h in sorted(done, key=lambda h: -h["result"])[:10])
    desc = (f"**{len(done)}** hits finished their {FOLLOW_DAYS}-day follow-up.\n"
            f"Average move after: **{cpct(avg, 1)}** · went up: **{ups} of {len(done)}**\n"
            f"Best: {best['symbol']} {cpct(best['result'], 1)} · Worst: {worst['symbol']} {cpct(worst['result'], 1)}")
    return card(title="🧾 How past hits turned out", description=desc,
                color=GREEN if avg > 0 else RED, fields=[("Results", lines, False)],
                footer="Real follow-up of earlier cards · this is the honest scorecard")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def score_old_hits(state, market, frames):
    """Fill in the 10-day result of hits old enough, using prices we already downloaded."""
    done = []
    for h in state["hits"]:
        if h["market"] != market or "result" in h:
            continue
        df = frames.get(h["symbol"])
        if df is None:
            continue
        after = df[df.index > pd.Timestamp(h["day"])]
        if len(after) >= FOLLOW_DAYS:
            h["result"] = float(after["Close"].iloc[FOLLOW_DAYS - 1] / h["price"] - 1)
            done.append(h)
    return done


def run_market(market, state, summary, skip, now, dry_run, force):
    print(f"Scanning {LABEL[market]}...")
    frames, names = load_market(market, skip)
    if not frames:
        print("  no data")
        return []
    day = latest_day(frames)
    key = day.isoformat()
    if state["last_day"].get(market) == key and not force:
        print(f"  {day:%Y-%m-%d} already judged")
        return []
    end = day_end(day, market)
    t = day_facts(frames, day, market, names)
    if t.empty:
        return []
    hits = t[t["hit"]].sort_values("vol_ratio", ascending=False)
    print(f"  {day:%Y-%m-%d}: {len(t)} symbols, {len(hits)} hits")

    surged_day = day.date().isoformat() if market == "crypto" else day.tz_convert("America/New_York").date().isoformat()
    surged = {k.split(":")[1] for k, v in state.get("surges", {}).items()
              if k.startswith(market) and v["day"] == surged_day}
    cards = [hit_card(r, market, end, summary, r["symbol"] in surged)
             for _, r in hits.head(MAX_HIT_CARDS).iterrows()]
    if cards:
        # Crypto breakouts (tested edge) → #signals. Stock hits (no edge in testing) → #scanner.
        send_cards(cards, dry_run=dry_run, webhook=WEBHOOK if market == "crypto" else SCANNER_WEBHOOK,
                   content=f"🔭 **{LABEL[market]} scan:** {len(hits)} hit{'s' * (len(hits) != 1)} "
                           f"for the day that closed {ts(end)}")

    if not force:
        for r in hits.head(MAX_HIT_CARDS).itertuples():      # the trading desk reviews the top hits
            desk.add_to_inbox(state, {"market": market, "symbol": r.symbol, "name": r.name, "price": r.price,
                                      "change": r.change, "vol_ratio": r.vol_ratio or 0, "dollar_vol": r.dollar_vol,
                                      "time": end, "why": "🔭 " + ("52-week high" if r.high52 else "30-day breakout")
                                                          + " on volume (daily close)"})
        if market == "crypto":
            wl = watchlist_coin_hits(day)
            print(f"  watchlist coins: {len(wl)} hit{'s' * (len(wl) != 1)} → desk")
            for r in wl.itertuples():
                desk.add_to_inbox(state, {"market": "crypto", "symbol": r.symbol, "name": r.symbol, "price": r.price,
                                          "change": r.change, "vol_ratio": r.vol_ratio or 0,
                                          "dollar_vol": r.dollar_vol, "time": end,
                                          "why": "🔭 Watchlist coin: " + ("52-week high" if r.high52 else "30-day breakout")
                                                 + " on volume (daily close)"})
        for r in hits.itertuples():
            state["hits"].append({"market": market, "symbol": r.symbol, "day": key, "price": r.price})
        state["last_day"][market] = key
    done = score_old_hits(state, market, frames) if not force else []
    extra = [r.symbol for r in hits.iloc[MAX_HIT_CARDS:].itertuples()]
    return [summary_card(market, t, end, extra)] + ([followup_card(done, now)] if done else [])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--market", choices=["crypto", "stocks"], help="only scan one market")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    state = load_json(STATE, {"last_day": {}, "hits": []})
    state.setdefault("checked", {})
    summary = load_json(os.path.join(HERE, "market_scan_summary.json"), {})
    skip = watchlist() | {s.replace("-", ".") for s in watchlist()}

    # 0. Live surges (every run, cheap)
    print("Checking live surges...")
    sp = u.sp500()
    surges.check(state, skip, dict(zip(sp.symbol, sp.name)), now, args.dry_run)

    # 0b. Market trend: one card when Bitcoin flips above/below its 200-day average (cheap, every run)
    print("Checking market trend...")
    trend.check(state, args.dry_run)

    # 1+2. Daily hits + summary, only when a new day has closed (the big download is skipped otherwise)
    markets = [args.market] if args.market else ["crypto", "stocks"]
    summaries = []
    for m in markets:
        due = due_day(m, now)
        if state["checked"].get(m) == due and not args.force:
            continue
        summaries += run_market(m, state, summary, skip, now, args.dry_run, args.force)
        # Only mark it done if the data really reached that day (Yahoo can lag); otherwise retry next run
        if not args.force and state["last_day"].get(m, "")[:10] >= due:
            state["checked"][m] = due

    # One daily summary post, after the US close (or whenever a run judged a new day).
    if summaries:
        send_cards(summaries, dry_run=args.dry_run, webhook=SCANNER_WEBHOOK,
                   content=f"📋 **Daily market summary** · {posted_now()}")

    # 3. The trading desk reviews everything the scout found this run, and follows open trades
    print("MA scout...")
    try:
        ma_exits = ma_scout.check(state, now, args.dry_run)
        if ma_exits:
            send_cards(ma_exits, dry_run=args.dry_run, webhook=desk.DESK_WEBHOOK, content="🗂️ **Desk trades closed**")
    except Exception as e:
        print(f"  ma scout failed ({type(e).__name__}: {e})")
    print("Trading desk...")
    desk.run(state, now, args.dry_run)

    # Keep the memory small: drop scored hits older than ~60 days
    cutoff = (now - pd.Timedelta(days=60)).isoformat()
    state["hits"] = [h for h in state["hits"] if "result" not in h or h["day"] >= cutoff]
    if not args.dry_run:
        with open(STATE, "w") as f:
            json.dump(state, f, indent=1)


if __name__ == "__main__":
    main()
