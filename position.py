"""
Position update every 5 min → #coinbase: how YOUR holdings are doing.

Your positions are private, so they are NOT stored in this (public) repo. They come from the
MY_POSITIONS secret / .env value, as JSON. Two ways:

  1. Automatic, from Coinbase (needs a VIEW-ONLY Coinbase API key):
        MY_POSITIONS=["SOL"]
     Balance, cost and buy time are read from your Coinbase history every hour.
     Key: the COINBASE_API_KEY_NAME + COINBASE_API_SECRET secrets, or locally cdp_api_key.txt.
  2. Typed in by hand:
        MY_POSITIONS=[{"symbol": "SOL", "invested": 64, "entry": 65.10, "bought": "2026-12-03T13:30:00Z"}]
  - invested: dollars you put in
  - entry:    the price you paid per coin (your app calls it "average cost")
  - bought:   when you bought (UTC), used for "high/low since you bought"

Facts only: price, moves and your gain/loss. It never says buy or sell.

    python position.py            # post now
    python position.py --dry-run  # print instead of sending
"""

import argparse
import json
import os
from datetime import datetime, timedelta, timezone

import requests

from discord_cards import COINBASE_WEBHOOK, GRAY, asof, card, cpct, posted_now, price, send_cards, stripe

HEADERS = {"User-Agent": "price-alert-bot position tracker"}
HERE = os.path.dirname(os.path.abspath(__file__))


def coinbase_client():
    """A Coinbase client using a VIEW-ONLY key. Refuses to run with a key that can trade or transfer."""
    from coinbase.rest import RESTClient
    name, secret = os.getenv("COINBASE_API_KEY_NAME", "").strip(), os.getenv("COINBASE_API_SECRET", "").strip()
    path = os.path.join(HERE, "cdp_api_key.txt")
    if not (name and secret) and os.path.exists(path):
        t = open(path).read()
        name, secret = t.split("NAME:", 1)[1].split("SECRET:", 1)[0].strip(), t.split("SECRET:", 1)[1].strip()
    if not (name and secret):
        raise RuntimeError("no Coinbase key set")
    c = RESTClient(api_key=name, api_secret=secret.replace("\\n", "\n"))
    perms = c.get("/api/v3/brokerage/key_permissions")
    if perms.get("can_trade") or perms.get("can_transfer"):
        raise RuntimeError("this Coinbase key can trade or transfer; use a View-only key")
    return c


def coinbase_position(sym, c):
    """Your balance, what it cost (fees included) and when you first bought, from Coinbase history."""
    accounts, after = [], None
    while True:
        params = {"limit": 100, **({"starting_after": after} if after else {})}
        r = c.get("/v2/accounts", params=params)
        accounts += r["data"]
        after = (r.get("pagination") or {}).get("next_starting_after")
        if not after:
            break
    balance, buys = 0.0, []
    for a in accounts:
        if a["currency"]["code"] != sym:
            continue
        balance += float(a["balance"]["amount"])
        tx = c.get(f"/v2/accounts/{a['id']}/transactions", params={"limit": 100})["data"]
        buys += [x for x in tx if x["type"] in ("buy", "advanced_trade_fill", "trade")
                 and float(x["amount"]["amount"]) > 0 and x["native_amount"]["currency"] == "USD"]
    if balance <= 0 or not buys:
        raise RuntimeError(f"no {sym} balance or buys found on Coinbase")
    coins_bought = sum(float(x["amount"]["amount"]) for x in buys)
    spent = sum(float(x["native_amount"]["amount"]) for x in buys)
    entry = spent / coins_bought                      # break-even price per coin, fees included
    first = min(x["created_at"] for x in buys)
    # How much went to fees/spread: what you paid vs. the market price at that minute
    fee = None
    try:
        t0 = datetime.fromisoformat(first.replace("Z", "+00:00"))
        r = requests.get(f"https://api.exchange.coinbase.com/products/{sym}-USD/candles",
                         params={"granularity": 60, "start": t0.isoformat(),
                                 "end": (t0 + timedelta(minutes=2)).isoformat()}, headers=HEADERS, timeout=10)
        mkt = sorted(r.json())[0][4]
        if len(buys) == 1:
            fee = spent - coins_bought * mkt
    except Exception:
        pass
    return {"symbol": sym, "invested": entry * balance, "entry": entry, "bought": first,
            "coins": balance, "fee": fee, "source": "Coinbase"}


def positions():
    """Your positions: strings are read live from Coinbase, dicts are used as typed."""
    raw = os.getenv("MY_POSITIONS", "").strip()
    items = json.loads(raw) if raw else []
    out, client = [], None
    for p in items:
        if isinstance(p, str):
            try:
                client = client or coinbase_client()
                p = coinbase_position(p.upper(), client)
            except Exception as e:
                print(f"couldn't read {p} from Coinbase: {type(e).__name__}: {str(e)[:80]}")
                p = {"symbol": p}
        out.append(p)
    return out


def candles(symbol, hours=48):
    """Hourly candles from Coinbase: list of (start_time, low, high, open, close, volume), oldest first."""
    end = datetime.now(timezone.utc)
    r = requests.get(f"https://api.exchange.coinbase.com/products/{symbol}-USD/candles",
                     params={"granularity": 3600, "start": (end - timedelta(hours=hours)).isoformat(),
                             "end": end.isoformat()}, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return sorted(r.json())


def spot(symbol):
    r = requests.get(f"https://api.coinbase.com/v2/prices/{symbol}-USD/spot", headers=HEADERS, timeout=10)
    r.raise_for_status()
    return float(r.json()["data"]["amount"]), datetime.now(timezone.utc)


def position_card(p):
    sym = p["symbol"].upper()
    now_price, when = spot(sym)
    c = candles(sym, 48)
    # Key each candle by when it ENDED (start + 1h), so "1 hour ago" really means the price 1 hour ago
    closes = {datetime.fromtimestamp(x[0], timezone.utc) + timedelta(hours=1): x[4] for x in c}
    def ago(h):
        t = max(t for t in closes if t <= when - timedelta(hours=h)) if any(t <= when - timedelta(hours=h) for t in closes) else None
        return closes[t] if t else None
    p1, p24 = ago(1), ago(24)

    fields = [
        ("Last hour", cpct(now_price / p1 - 1, 1) if p1 else "⚪ n/a", True),
        ("Last 24 hours", cpct(now_price / p24 - 1, 1) if p24 else "⚪ n/a", True),
    ]
    color = stripe(now_price / p1 - 1) if p1 else GRAY
    entry = p.get("entry")
    if entry:
        invested = float(p.get("invested", 0))
        coins = invested / entry
        value = coins * now_price
        gain = value - invested
        fields += [
            ("Your position", f"**${value:,.2f}** (you put in ${invested:,.2f})", False),
            ("Gain / loss", f"{cpct(now_price / entry - 1, 1)} · **{'+' if gain >= 0 else '-'}${abs(gain):,.2f}**", True),
            ("Break-even price" if p.get("source") else "You bought at",
             price(entry) + (" _(fees included)_" if p.get("source") else ""), True),
            ("Coins held", f"{coins:.4f} {sym}", True),
        ]
        if p.get("fee") is not None:
            fields.append(("Fees + spread when you bought", f"${p['fee']:,.2f} ({p['fee'] / invested:.1%} of your buy)", True))
        color = stripe(gain / invested)
        if p.get("bought"):
            since = [x for x in c if datetime.fromtimestamp(x[0], timezone.utc) >= datetime.fromisoformat(p["bought"].replace("Z", "+00:00")) - timedelta(hours=1)]
            if since:
                hi, lo = max(x[2] for x in since), min(x[1] for x in since)
                fields.append(("Since you bought", f"high {price(hi)} ({cpct(hi / entry - 1, 1)}) · "
                                                   f"low {price(lo)} ({cpct(lo / entry - 1, 1)})", False))
    else:
        fields.append(("Your position", "_Add your buy price (`entry`) to see your gain/loss._", False))

    return card(title=f"💼 Your {sym} · {price(now_price)}",
                description=f"{asof(when)}\n{posted_now()}", color=color, fields=fields,
                footer=f"Position update every 5 min · facts only, not advice"
                       + (" · live from your Coinbase (view-only)" if p.get("source") else " · fees not included"))


# ---------------------------------------------------------------------------
# 🚨 Drop alert: pings you once when a holding falls DROP_ALERT below what you paid
# ---------------------------------------------------------------------------

DROP_ALERT = float(os.getenv("POSITION_DROP_ALERT", "0.10"))   # 10% below your break-even price
REARM = 0.02            # re-arms once the price recovers to within 8% (so it can warn you again)
STATE = os.path.join(HERE, "position_state.json")


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def drop_check(p, state, now_price=None):
    """Returns a 🚨 card the first time the price falls DROP_ALERT below your entry, else None."""
    entry = p.get("entry")
    if not entry:
        return None
    sym = p["symbol"].upper()
    now_price = now_price or spot(sym)[0]
    line = entry * (1 - DROP_ALERT)
    s = state.setdefault(sym, {"alerted": False})
    if now_price <= line and not s["alerted"]:
        s["alerted"] = True
        coins = p.get("coins") or p["invested"] / entry
        value, paid = coins * now_price, coins * entry
        return card(
            title=f"🚨 {sym} is down {DROP_ALERT:.0%}+ from what you paid · {price(now_price)}",
            description=(f"{asof(datetime.now(timezone.utc))}\n{posted_now()}\n\n"
                         f"Your alert line was **{price(line)}** ({DROP_ALERT:.0%} below your break-even of {price(entry)})."),
            color=0xE74C3C,
            fields=[("Your position", f"**${value:,.2f}** (you paid ${paid:,.2f})", True),
                    ("Gain / loss", f"{cpct(now_price / entry - 1, 1)} · **-${paid - value:,.2f}**", True)],
            footer="The alert you asked for · the decision is yours · fires once per drop",
        )
    if now_price > entry * (1 - DROP_ALERT + REARM):
        s["alerted"] = False
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    state = load_state()
    cards, alerts = [], []
    for p in positions():
        try:
            cards.append(position_card(p))
            a = drop_check(p, state)
            if a:
                alerts.append((p["symbol"].upper(), a))
        except Exception as e:
            print(f"couldn't build {p.get('symbol')}: {type(e).__name__}")
    # The 🚨 alert goes first, as its own message, so it stands out from the regular updates
    for sym, a in alerts:
        send_cards([a], dry_run=args.dry_run, webhook=COINBASE_WEBHOOK,
                   content=f"🚨 **{sym} dropped {DROP_ALERT:.0%}+ below what you paid**")
    if cards:
        send_cards(cards, dry_run=args.dry_run, webhook=COINBASE_WEBHOOK)
    else:
        print("no positions set (MY_POSITIONS is empty)")
    if not args.dry_run:
        with open(STATE, "w") as f:
            json.dump(state, f)


if __name__ == "__main__":
    main()
