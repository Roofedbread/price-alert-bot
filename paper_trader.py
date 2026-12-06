"""
🤖 Paper-trading robot: follows ONE rule on your 8 symbols with FAKE money in an Alpaca paper account.

The rule: range breakout on daily bars (the same rule and settings as signals.py and strategy-lab).
  - the rule says "own it"  and the bot doesn't → buy $10,000 (fake) of it
  - the rule says "be out"  and the bot owns it → sell all of it
Alpaca itself is the bot's memory: it compares what the rule wants with what the account holds,
so a missed run fixes itself on the next one.

Since 2026-12-05 it also runs a SECOND rule in its own $10,000 sleeve: ₿ hold Bitcoin only while its daily
close is above its 200-day average (ranked 2nd of 11 in strategy-lab/strategy_compare.py).

Every Monday it posts a scoreboard: the bot vs. simply buying $10,000 of each symbol and holding,
plus the ₿ trend rule vs. simply holding $10,000 of Bitcoin.
That comparison is the whole point. If the bot can't beat holding, the rule isn't worth using.

SAFETY: this file only ever talks to Alpaca's PAPER address, and it refuses to run if the account
isn't a paper account. It cannot touch real money.

Keys (paper keys only) go in .env / GitHub secrets: ALPACA_API_KEY_ID and ALPACA_API_SECRET_KEY.
Trades post to DISCORD_PAPER_WEBHOOK_URL (falls back to #signals).

    python paper_trader.py --dry-run       # show what it would do, place no orders
    python paper_trader.py                 # run for real (on the paper account)
    python paper_trader.py --scoreboard    # post the scoreboard now
"""

import argparse
import json
import os
import time
from datetime import datetime, timezone

import requests
import yaml

from discord_cards import (BLUE, GRAY, GREEN, HERE, RED, WEBHOOK, asof, card, cpct, posted_now, price,
                           send_cards, stripe)
from signals import bar_end, get_bars, log
from strategies import range_breakout

PAPER_URL = "https://paper-api.alpaca.markets"     # fixed on purpose: never the live address
SLICE = 10_000                                     # fake dollars per symbol
STATE = os.path.join(HERE, "paper_state.json")
PAPER_WEBHOOK = os.getenv("DISCORD_PAPER_WEBHOOK_URL", "").strip() or WEBHOOK
FOOTER = "🤖 Paper bot · fake money (Alpaca paper) · a rule firing, not advice"


# ---------------------------------------------------------------------------
# Alpaca (paper only)
# ---------------------------------------------------------------------------

def alpaca(method, path, **kw):
    key, secret = os.getenv("ALPACA_API_KEY_ID", "").strip(), os.getenv("ALPACA_API_SECRET_KEY", "").strip()
    if not (key and secret):
        raise RuntimeError("no Alpaca paper keys set (ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY)")
    r = requests.request(method, PAPER_URL + path, timeout=20,
                         headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"Alpaca {method} {path} → {r.status_code}: {r.text[:200]}")
    return r.json() if r.text else None


def check_paper_account():
    """Refuse to run unless this is a paper account (their numbers start with 'PA')."""
    acct = alpaca("GET", "/v2/account")
    if not str(acct.get("account_number", "")).startswith("PA"):
        raise RuntimeError("this is not an Alpaca PAPER account; refusing to trade")
    return acct


def alpaca_symbol(sym, kind):
    return f"{sym}/USD" if kind == "crypto" else sym      # orders: "BTC/USD", positions: "BTCUSD"


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------

def load_cfg():
    with open(os.path.join(HERE, "signals.yaml")) as f:
        return yaml.safe_load(f)


def symbols(cfg):
    return [(s, k) for k in ("crypto", "stocks") for s in (cfg["symbols"].get(k) or [])]


def rule_wants(sym, kind, cfg, now):
    """1 = the rule wants to own it, 0 = be in cash. Judged on the last FINISHED daily bar."""
    df = get_bars(sym, kind, "daily", now)
    pos = range_breakout(df, **cfg["strategies"]["range_breakout"]["params"])
    flips = pos.index[pos.diff().fillna(0) != 0]
    flipped = flips[-1] if len(flips) else df.index[0]     # the bar where the rule last changed its mind
    return int(pos.iloc[-1]), float(df["Close"].iloc[-1]), df.index[-1], flipped, float(df["Close"][flipped])


# ---------------------------------------------------------------------------
# ₿ Second strategy, its own $10,000 "sleeve": hold Bitcoin only while it's above its 200-day average.
# Added 2026-12-05 after strategy-lab/strategy_compare.py ranked it 2nd of 11 (behind only the desk) on
# return per unit of risk. It shares the account's BTC position with the breakout rule, so the sleeve
# remembers exactly how much BTC it owns (state["trend"]) and each strategy only ever sells its own share.
# ---------------------------------------------------------------------------

TREND_SLICE = 10_000
TREND_FOOTER = "₿ Trend rule · fake money (Alpaca paper) · a rule firing, not advice"


def trend_wants(now):
    """(want 1/0, last close, 200-day average, bar time), judged on the last FINISHED daily bar."""
    df = get_bars("BTC", "crypto", "daily", now)
    ma = df["Close"].rolling(200).mean()
    if len(df) < 201 or ma.isna().iloc[-1]:
        raise ValueError("not enough daily history for a 200-day average")
    close, avg = float(df["Close"].iloc[-1]), float(ma.iloc[-1])
    return int(close > avg), close, avg, df.index[-1]


def wait_fill(order_id, tries=8):
    """Paper crypto orders fill in a second or two; wait for the filled quantity and price."""
    for _ in range(tries):
        o = alpaca("GET", f"/v2/orders/{order_id}")
        if o["status"] == "filled":
            return float(o["filled_qty"]), float(o["filled_avg_price"])
        time.sleep(2)
    raise RuntimeError(f"order {order_id} not filled yet (status {o['status']})")


def trend_card(side, close, avg, bar_time, qty, fill, pl=None):
    gap = close / avg - 1
    end = bar_end(bar_time, "crypto", "daily").to_pydatetime()
    if side == "buy":
        what = f"Bought **${TREND_SLICE:,.0f}** of fake BTC ({qty:.6f} BTC at {price(fill)})"
        why = f"Bitcoin closed at {price(close)}, **above** its 200-day average of {price(avg)} ({cpct(gap, 1)})"
    else:
        what = (f"Sold the sleeve's {qty:.6f} BTC at {price(fill)} · result "
                f"{'+' if pl >= 0 else '-'}${abs(pl):,.2f}")
        why = f"Bitcoin closed at {price(close)}, **below** its 200-day average of {price(avg)} ({cpct(gap, 1)})"
    return card(title=f"₿ Trend rule {'BOUGHT' if side == 'buy' else 'SOLD'} BTC",
                description=f"{asof(end, 'Daily close from')}\n{posted_now()}\n\n**Why:** {why}.\n{what}",
                color=GREEN if side == "buy" else RED, footer=TREND_FOOTER)


def run_trend(state, held, pending, now, dry_run, cards):
    """The sleeve's whole job: compare what the rule wants with what the sleeve owns, and fix it."""
    t = state.setdefault("trend", {"qty": 0.0, "entry": 0.0, "realized": 0.0, "trades": 0})
    try:
        want, close, avg, bar_time = trend_wants(now)
    except Exception as e:
        log(f"₿ trend rule: skipped ({type(e).__name__}: {e})")
        return None
    if "started" not in t:
        t.update(started=now.isoformat(), start_price=close)
        log("₿ trend rule: first run, start price saved for its buy & hold comparison")
    have = t["qty"] > 0
    log(f"₿ trend rule: BTC {price(close)} vs 200-day {price(avg)} → wants {'IN' if want else 'OUT'} · "
        f"sleeve is {'IN' if have else 'OUT'}")
    if want == have or "BTC/USD" in pending or "BTCUSD" in pending:
        return close
    if dry_run:
        log(f"  → would {'BUY' if want else 'SELL'} the sleeve's BTC")
        return close
    try:
        if want:
            o = alpaca("POST", "/v2/orders", json={"symbol": "BTC/USD", "notional": str(TREND_SLICE),
                                                    "side": "buy", "type": "market", "time_in_force": "gtc"})
            qty, fill = wait_fill(o["id"])
            t.update(qty=qty, entry=fill, trades=t["trades"] + 1)
            cards.append(trend_card("buy", close, avg, bar_time, qty, fill))
            log(f"  → BOUGHT {qty:.6f} BTC for the sleeve at {price(fill)}")
        else:
            o = alpaca("POST", "/v2/orders", json={"symbol": "BTC/USD", "qty": f"{t['qty']:.9f}",
                                                    "side": "sell", "type": "market", "time_in_force": "gtc"})
            qty, fill = wait_fill(o["id"])
            pl = (fill - t["entry"]) * qty
            t.update(qty=0.0, entry=0.0, realized=t["realized"] + pl, trades=t["trades"] + 1)
            cards.append(trend_card("sell", close, avg, bar_time, qty, fill, pl))
            log(f"  → SOLD the sleeve's {qty:.6f} BTC at {price(fill)} ({pl:+,.2f})")
    except Exception as e:
        log(f"₿ trend rule: order failed ({e})")
    return close


def trend_pl(state, btc_now):
    t = state.get("trend") or {}
    return t.get("realized", 0.0) + t.get("qty", 0.0) * (btc_now - t.get("entry", 0.0))


# ---------------------------------------------------------------------------
# State: when the bot started + starting prices, for the buy & hold comparison
# ---------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE, "w") as f:
        json.dump(state, f, indent=1)


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------

def trade_card(side, sym, kind, close, bar_time, flipped, flip_close, held=None, market_open=True):
    flip_end = int(bar_end(flipped, kind, "daily").timestamp())
    when = "on the latest daily close" if flipped == bar_time else f"on <t:{flip_end}:D> (the rule has said so since then)"
    if side == "buy":
        why = (f"closed at {price(flip_close)} {when}, above its highest high of the previous 30 days "
               f"(breakout). Latest close: {price(close)}")
        what = (f"Bought **${SLICE:,.0f}** of fake {sym}"
                + (" · fills at the next market open" if kind == "stocks" and not market_open else ""))
        color = GREEN
    else:
        why = (f"closed at {price(flip_close)} {when}, below its lowest low of the previous 30 days "
               f"(breakdown). Latest close: {price(close)}")
        pl = float(held["unrealized_pl"]) if held else None
        what = f"Sold all fake {sym}" + (f" · result {'+' if pl >= 0 else '-'}${abs(pl):,.2f} "
                                          f"({cpct(float(held['unrealized_plpc']), 1)})" if held else "")
        color = RED
    end = bar_end(bar_time, kind, "daily").to_pydatetime()
    return card(title=f"🤖 Paper bot {'BOUGHT' if side == 'buy' else 'SOLD'} {sym}",
                description=f"{asof(end, 'Daily close from')}\n{posted_now()}\n\n**Why:** {sym} {why}.\n{what}",
                color=color, footer=FOOTER)


def scoreboard_card(acct, positions, state, prices, now):
    start = datetime.fromisoformat(state["started"])
    start_eq = state.get("start_equity", 100_000.0)
    btc_now = prices.get("BTC")
    sleeve = trend_pl(state, btc_now) if btc_now else 0.0
    bot = float(acct["equity"]) - start_eq - sleeve        # breakout rule only: take the sleeve out
    hold = sum(SLICE * prices[s] / p0 - SLICE for s, p0 in state["start_prices"].items() if s in prices)
    days = max(round((now - start).total_seconds() / 86400), 0)
    lines = []
    for p in sorted(positions, key=lambda p: -float(p["unrealized_pl"])):
        lines.append(f"{cpct(float(p['unrealized_plpc']), 1)} **{p['symbol'].replace('USD', '') if p['asset_class'] == 'crypto' else p['symbol']}** "
                     f"${float(p['market_value']):,.0f}")
    total = SLICE * len(state["start_prices"])
    return card(
        title=f"🤖 Paper bot scoreboard · day {days}",
        description=(f"{asof(now)}\n{posted_now()}\n\nSince <t:{int(start.timestamp())}:D>, with "
                     f"${SLICE:,.0f} fake per symbol (${total:,.0f} total):"),
        color=stripe(bot - hold),
        fields=[
            ("🤖 The bot (range breakout)", f"{cpct(bot / total, 1)} · **{'+' if bot >= 0 else '-'}${abs(bot):,.2f}**", True),
            ("📦 Just buy & hold", f"{cpct(hold / total, 1)} · **{'+' if hold >= 0 else '-'}${abs(hold):,.2f}**", True),
            ("Verdict so far", ("🟢 The bot is ahead" if bot > hold else "🔴 Holding is ahead")
             + (" · too early to mean much (wait a few months)" if days < 90 else ""), False),
            ("Bot is holding now", "\n".join(lines) or "Nothing, all in cash", False),
        ] + trend_fields(state, btc_now, now),
        footer=FOOTER)


def trend_fields(state, btc_now, now):
    """The ₿ trend sleeve vs simply holding $10,000 of BTC since the sleeve started."""
    t = state.get("trend") or {}
    if not btc_now or "started" not in t:
        return []
    pl = trend_pl(state, btc_now)
    hold = TREND_SLICE * btc_now / t["start_price"] - TREND_SLICE
    days = max(round((now - datetime.fromisoformat(t["started"])).total_seconds() / 86400), 0)
    status = (f"holding {t['qty']:.6f} BTC (bought at {price(t['entry'])})" if t.get("qty")
              else "in cash: Bitcoin is below its 200-day average")
    return [
        ("₿ Trend rule (BTC above its 200-day)", f"{cpct(pl / TREND_SLICE, 1)} · **{'+' if pl >= 0 else '-'}${abs(pl):,.2f}**", True),
        ("📦 Just hold $10k BTC", f"{cpct(hold / TREND_SLICE, 1)} · **{'+' if hold >= 0 else '-'}${abs(hold):,.2f}**", True),
        ("₿ Trend rule now", f"{status} · {t.get('trades', 0)} trades in {days} days"
         + (" · too early to mean much" if days < 90 else ""), False),
    ]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="show what it would do; no orders, no posts")
    ap.add_argument("--scoreboard", action="store_true", help="post the scoreboard now")
    args = ap.parse_args()
    now = datetime.now(timezone.utc)
    cfg, state = load_cfg(), load_state()
    if not os.getenv("ALPACA_API_KEY_ID", "").strip():
        log("no Alpaca paper keys set yet; nothing to do")
        return

    acct = check_paper_account()
    held = {p["symbol"]: p for p in alpaca("GET", "/v2/positions")}
    pending = {o["symbol"] for o in alpaca("GET", "/v2/orders", params={"status": "open"})}
    market_open = alpaca("GET", "/v2/clock")["is_open"]
    log(f"paper account OK · equity ${float(acct['equity']):,.2f} · holding {sorted(held) or 'nothing'}")

    cards, prices = [], {}
    # ₿ The trend sleeve goes first; then re-read positions so the breakout rule sees the result
    run_trend(state, held, pending, now, args.dry_run, cards)
    if not args.dry_run:
        held = {p["symbol"]: p for p in alpaca("GET", "/v2/positions")}
        pending = {o["symbol"] for o in alpaca("GET", "/v2/orders", params={"status": "open"})}
    sleeve_qty = (state.get("trend") or {}).get("qty", 0.0)
    for sym, kind in symbols(cfg):
        try:
            want, close, bar_time, flipped, flip_close = rule_wants(sym, kind, cfg, now)
        except Exception as e:
            log(f"{sym}: skipped ({type(e).__name__}: {e})")
            continue
        prices[sym] = close
        order_sym = alpaca_symbol(sym, kind)
        pos_sym = order_sym.replace("/", "")
        mine = sleeve_qty if pos_sym == "BTCUSD" else 0.0     # BTC the trend sleeve owns isn't the bot's
        own_qty = float(held[pos_sym]["qty"]) - mine if pos_sym in held else 0.0
        have = own_qty > 1e-6
        log(f"{sym}: rule wants {'IN' if want else 'OUT'} · bot is {'IN' if have else 'OUT'}"
            + (" · order pending" if order_sym in pending or pos_sym in pending else ""))
        if order_sym in pending or pos_sym in pending or want == have:
            continue
        if args.dry_run:
            log(f"  → would {'BUY' if want else 'SELL'} {sym}")
            continue
        try:
            if want:
                alpaca("POST", "/v2/orders", json={
                    "symbol": order_sym, "notional": str(SLICE), "side": "buy", "type": "market",
                    "time_in_force": "gtc" if kind == "crypto" else "day"})
                cards.append(trade_card("buy", sym, kind, close, bar_time, flipped, flip_close, market_open=market_open))
                log(f"  → BOUGHT ${SLICE:,} of {sym}")
            elif mine > 0:     # the sleeve also holds this coin: sell only the bot's own share
                alpaca("POST", "/v2/orders", json={"symbol": order_sym, "qty": f"{own_qty:.9f}", "side": "sell",
                                                    "type": "market", "time_in_force": "gtc"})
                cards.append(trade_card("sell", sym, kind, close, bar_time, flipped, flip_close))
                log(f"  → SOLD the bot's {own_qty:.6f} {sym} (kept the trend sleeve's share)")
            else:
                alpaca("DELETE", f"/v2/positions/{pos_sym}")
                cards.append(trade_card("sell", sym, kind, close, bar_time, flipped, flip_close, held[pos_sym]))
                log(f"  → SOLD all {sym}")
        except Exception as e:
            log(f"{sym}: order failed ({e})")

    # First run: remember the start, so the scoreboard can compare against buy & hold from today
    if "started" not in state and len(prices) == len(symbols(cfg)):
        state.update(started=now.isoformat(), start_equity=float(acct["equity"]), start_prices=prices)
        log("first run: start prices saved for the buy & hold comparison")

    week = now.strftime("%G-W%V")
    if "started" in state and (args.scoreboard or (now.weekday() == 0 and now.hour >= 13
                                                   and state.get("scoreboard_week") != week)):
        acct = alpaca("GET", "/v2/account")
        cards.append(scoreboard_card(acct, alpaca("GET", "/v2/positions"), state, prices, now))
        state["scoreboard_week"] = week

    if cards:
        send_cards(cards, dry_run=args.dry_run, webhook=PAPER_WEBHOOK)
    if not args.dry_run:
        save_state(state)


if __name__ == "__main__":
    main()
