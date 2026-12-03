"""
🗂️ The trading desk: four "agents" (rule-based, free) that review every unusual-volume find.

  🔭 1. Volume scout   = market_scan.py + surges.py (already running). They drop finds in the desk's inbox.
         + 📈 MA scout = ma_scout.py: moving-average golden crosses (settings in ma_cross.yaml).
  📰 2. News reporter  = pulls the latest headlines and tags the likely reason (earnings, listing, hack...).
  📐 3. Trade planner  = sets entry, stop-loss, target and a time limit from the coin/stock's own volatility.
  🤨 4. Skeptic        = tries to kill the trade with a checklist, then says BUY, WAIT or SKIP.

Every candidate is followed with FAKE money, BUYs and SKIPs alike, until it hits its stop, its target
or the time limit. The Monday scorecard compares them: if SKIPs do as well as BUYs, the skeptic isn't
adding anything and its rules need work. That's the honest test.

Rules written by Claude (the "head of desk"); review them in a chat with "desk review".
Facts and rules firing, not advice. Nothing here touches real money.

Runs inside market_scan.py (same job, same memory file). Posts to DISCORD_DESK_WEBHOOK_URL (#trade-desk) only.
"""

import csv
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

import pandas as pd
import requests
import yfinance as yf

import universe as u
from discord_cards import GRAY, GREEN, RED, card, cpct, posted_now, price, send_cards, ts

# Only #trade-desk (no fallback, so other channels never get desk cards). Unset = the desk still
# reviews and tracks everything, it just doesn't post.
DESK_WEBHOOK = os.getenv("DISCORD_DESK_WEBHOOK_URL", "").strip()
FOOTER = "🗂️ Trading desk · rules by Claude · fake money, not advice"
STAKE = 200                # fake dollars per desk trade (5 × $200 = the $1,000 budget)
COST = {"crypto": 0.006, "stocks": 0.0005}   # per side, same as the backtests
TIME_LIMIT_DAYS = 10
MAX_OPEN_BUYS = 5
REVIEW_COOLDOWN_DAYS = 3       # don't re-review the same symbol within 3 days
AMBER = 0xF1C40F
# 📒 Permanent trade journal: one row per desk trade (BUY, WAIT and SKIP alike), never trimmed.
# The cloud job commits it to GitHub after each run, so desk reviews can use the full history.
JOURNAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "journal", "desk_journal.csv")
JOURNAL_COLS = ["id", "opened", "symbol", "market", "strategy", "verdict", "scout", "entry", "stop", "target",
                "risk_pct", "change", "vol_ratio", "dollar_vol_m", "market_mood", "news_count", "catalysts",
                "passed", "deal_breakers", "worries", "on_alpaca", "status", "closed", "exit", "exit_reason",
                "result_pct", "pl_usd"]


# ===========================================================================
# 📰 2. News reporter
# ===========================================================================

# What a headline most likely means. First match wins, so the scary ones go first.
CATALYSTS = [
    ("🚨 Hack / exploit", r"\bhack|exploit|drained|stolen|breach", "danger"),
    ("⚖️ Legal / regulator", r"\bSEC\b|lawsuit|sued|probe|investigation|charged|fraud|indict", "danger"),
    ("🧾 Share sale (dilution)", r"offering|dilut|share sale|convertible", "danger"),
    ("🎈 Pump talk", r"pump|meme rally|to the moon|100x|1000x", "danger"),
    ("📊 Earnings", r"earnings|quarter|Q[1-4]\b|revenue|guidance|EPS", "earnings"),
    ("🤝 Deal / takeover", r"acqui|merger|buyout|takeover|to buy\b|deal", "news"),
    ("🏦 Exchange listing", r"\blist(s|ing|ed)\b|binance|coinbase|robinhood adds|upbit", "news"),
    ("⬆️ Analyst upgrade", r"upgrade|raises (price )?target|\boutperform\b|\boverweight\b", "news"),
    ("⬇️ Analyst downgrade", r"downgrade|cuts target|underperform|underweight", "danger"),
    ("💊 FDA / trial", r"\bFDA\b|trial|approval", "news"),
    ("🤝 Partnership / product", r"partner|launch|unveil|integrat|ETF", "news"),
]

_COIN_NAMES = {}


def coin_name(sym):
    """'SOL' -> 'Solana' (from Coinbase's free currency list), so news searches find articles."""
    if not _COIN_NAMES:
        try:
            for c in requests.get("https://api.exchange.coinbase.com/currencies", headers=u.HEADERS, timeout=20).json():
                _COIN_NAMES[c["id"]] = c.get("name") or c["id"]
        except Exception:
            pass
    return _COIN_NAMES.get(sym, sym)


def headlines(sym, market, name, max_age_hours=48):
    """[(time, source, title, link)] newest first. Free sources only."""
    out, cutoff = [], datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    if market == "stocks":
        try:
            for n in yf.Ticker(sym).news[:15]:
                c = n.get("content", n)
                when = datetime.fromisoformat(c["pubDate"].replace("Z", "+00:00"))
                link = (c.get("canonicalUrl") or {}).get("url", "")
                out.append((when, (c.get("provider") or {}).get("displayName", "Yahoo"), c["title"], link))
        except Exception:
            pass
    if not out:
        # Google News search feed. Its terms allow personal, non-commercial use (fine for your own
        # Discord). If this desk ever becomes a paid product, switch to a news API that allows that.
        q = f'"{name}" crypto' if market == "crypto" else f'"{name}" stock'
        try:
            r = requests.get(f"https://news.google.com/rss/search?q={quote_plus(q)}+when:2d&hl=en-US&gl=US&ceid=US:en",
                             headers=u.HEADERS, timeout=20)
            for it in ET.fromstring(r.content).iter("item"):
                when = pd.Timestamp(it.findtext("pubDate")).tz_convert("UTC").to_pydatetime()
                src = it.findtext("source") or "Google News"
                out.append((when, src, it.findtext("title", "").rsplit(" - ", 1)[0], it.findtext("link", "")))
        except Exception:
            pass
    return sorted([h for h in out if h[0] >= cutoff], key=lambda h: h[0], reverse=True)[:6]


def reporter(c):
    """Headlines + the likely reason for the move."""
    name = coin_name(c["symbol"]) if c["market"] == "crypto" else c.get("name", c["symbol"])
    # Only headlines that actually name this coin/company (Yahoo mixes in other stocks' news)
    words = {c["symbol"].lower(), name.lower(), name.split()[0].lower().strip(",.")}
    words = {w for w in words if len(w) >= 3}
    news = [h for h in headlines(c["symbol"], c["market"], name)
            if any(re.search(rf"\b{re.escape(w)}\b", h[2].lower()) for w in words)]
    found = []
    for label, pattern, kind in CATALYSTS:
        if kind == "earnings" and c["market"] == "crypto":
            continue      # coins don't report earnings; "Q4"/"revenue" in crypto headlines is noise
        if any(re.search(pattern, h[2], re.I) for h in news):
            found.append((label, kind))
    return {"news": news, "catalysts": found, "coin_name": name}


# ===========================================================================
# 📐 3. Trade planner
# ===========================================================================

def daily_bars(sym, market):
    df = u.crypto_history(sym, days=120) if market == "crypto" else u.stock_history([sym], "6mo").get(sym)
    if df is not None and not df.empty:
        df.index = pd.to_datetime(df.index, utc=True)     # always UTC-aware, so date math is safe
    return df


def planner(c, df):
    """Entry = now. Stop = 2 average daily swings below (ATR). Target = 2x the risk. Exit after 10 days."""
    hl = df["High"] - df["Low"]
    prev_close = df["Close"].shift(1)
    tr = pd.concat([hl, (df["High"] - prev_close).abs(), (df["Low"] - prev_close).abs()], axis=1).max(axis=1)
    atr = float(tr.rolling(14).mean().iloc[-1])
    entry = c["price"]
    stop = entry - 2 * atr
    return {"entry": entry, "stop": stop, "target": entry + 2 * (entry - stop),
            "risk_pct": (entry - stop) / entry, "atr_pct": atr / entry}


# ===========================================================================
# 🤨 4. Skeptic
# ===========================================================================

def market_mood(market):
    """Is the whole market in an uptrend? BTC (crypto) or SPY (stocks) vs its 200-day average."""
    try:
        sym = "BTC-USD" if market == "crypto" else "SPY"
        close = yf.Ticker(sym).history(period="1y", interval="1d")["Close"]
        return float(close.iloc[-1] / close.rolling(200).mean().iloc[-1] - 1)
    except Exception:
        return None


def skeptic(c, news, plan, open_buys, mood):
    """Returns (verdict, checks). Each check: (ok, text). ok: True = passes, False = deal-breaker, None = worry."""
    checks = []
    m = c["market"]
    # 1. Has this kind of move ever worked in testing?
    if c.get("edge"):
        checks.append(tuple(c["edge"]))        # the MA scout's live backtest of its own settings
    elif m == "crypto":
        checks.append((True, "Pattern has a (weak) tested edge: crypto breakouts on volume jumped 19% of the time vs 10% normally"))
    else:
        checks.append((False, "Pattern tested **no better than random** on S&P 500 stocks (5-year study)"))
    # 2. Is it easy to manipulate?
    if m == "crypto" and c["dollar_vol"] < 10e6:
        checks.append((False, f"Thin trading (${c['dollar_vol'] / 1e6:,.1f}M today): easy to pump and dump"))
    else:
        checks.append((True, f"Enough trading volume (${c['dollar_vol'] / 1e6:,.0f}M today)"))
    # 3. Are we chasing?
    chase = 0.40 if m == "crypto" else 0.15
    if c["change"] >= chase:
        checks.append((False, f"Already up {c['change']:.0%}: buying now is chasing; big jumps often give some back"))
    else:
        checks.append((True, f"Not overextended yet (up {c['change']:.0%})"))
    # 4. What does the news say?
    kinds = {k for _, k in news["catalysts"]}
    if "danger" in kinds:
        bad = ", ".join(l for l, k in news["catalysts"] if k == "danger")
        checks.append((False, f"Red-flag news: {bad}"))
    elif not news["news"]:
        checks.append((None, "No news found: a move with no reason is often a pump, or the news isn't out yet"))
    elif not news["catalysts"]:
        checks.append((None, "Headlines, but no clear catalyst: the move may be traders piling in, not news"))
    elif "earnings" in kinds:
        checks.append((None, "Earnings-driven: these moves are real but often fade after day one"))
    else:
        checks.append((True, "There's a visible reason: " + ", ".join(l for l, _ in news["catalysts"])))
    # 5. Is the risk sane?
    if plan["risk_pct"] > 0.25:
        checks.append((False, f"Stop-loss would be {plan['risk_pct']:.0%} away: too wild to size sensibly"))
    else:
        checks.append((True, f"Risk to the stop: {plan['risk_pct']:.0%}"))
    # 6. Is the whole market with us?
    if mood is not None and mood < 0:
        if m == "crypto":
            # Tested (strategy-lab/desk_study.py, 5 years, 1,249 trades): crypto finds made +1.5% on average
            # with BTC above its 200-day, but -1.1% below it, in both early and recent years. Deal-breaker.
            checks.append((False, f"Bitcoin is {abs(mood):.0%} below its 200-day average: in testing, crypto "
                                  "breakouts in down markets lost money (avg -2.3% per trade)"))
        else:
            checks.append((None, "The S&P 500 is below its 200-day average: breakouts fail more often in down markets"))
    # 7. Too many bets at once?
    if open_buys >= MAX_OPEN_BUYS:
        checks.append((None, f"Desk already has {open_buys} open trades (max {MAX_OPEN_BUYS})"))

    if any(ok is False for ok, _ in checks):
        verdict = "SKIP"
    elif sum(ok is None for ok, _ in checks) >= 2 or open_buys >= MAX_OPEN_BUYS:
        verdict = "WAIT"
    else:
        verdict = "BUY"
    return verdict, checks


# ===========================================================================
# Cards
# ===========================================================================

VERDICT = {"BUY": ("🟢 BUY", GREEN), "WAIT": ("🟡 WAIT", AMBER), "SKIP": ("🔴 SKIP", RED)}


def desk_card(c, news, plan, verdict, checks, note=None):
    label, color = VERDICT[verdict]
    nm = news["coin_name"] if c["market"] == "crypto" else c.get("name", c["symbol"])
    # Links only when short (Google News links are ~300 characters and eat Discord's size limit)
    lines = [(f"• [{h[2][:100]}]({h[3]})" if h[3] and len(h[3]) < 160 else f"• {h[2][:100]}")
             + f" · _{h[1]}, <t:{int(h[0].timestamp())}:R>_" for h in news["news"][:4]]
    why = ", ".join(l for l, _ in news["catalysts"]) or "no clear reason in the headlines"
    icon = {True: "✅", False: "❌", None: "⚠️"}
    ma = c.get("strategy") == "ma_cross"
    buy = f"{c['shares']} share{'s' * (c['shares'] > 1)}" if ma else f"${STAKE:,}"
    exits = (f"exit on the next death cross (or the stop)" if ma
             else f"target {price(plan['target'])} ({cpct(2 * plan['risk_pct'], 0)}) · max {TIME_LIMIT_DAYS} days")
    action = {"BUY": f"Desk buys **{buy}** (fake) now.",
              "WAIT": "Desk holds off. Tracked anyway, to learn whether waiting was right.",
              "SKIP": "Desk passes. Tracked anyway, to learn whether skipping was right."}[verdict]
    return card(
        title=f"🗂️ {label} · {c['symbol']} ({nm}) @ {price(c['price'])}",
        description=(f"🕒 Price as of {ts(c['time'])}\n{posted_now()}\n\n"
                     f"🔭 **Scout:** {c['why']} · **{cpct(c['change'], 1)}** on **{c['vol_ratio']:.1f}×** normal volume\n"
                     f"📰 **Reporter:** possible reason (keyword match): **{why}**\n" + ("\n".join(lines) or "_No headlines in the last 48h_")),
        color=color,
        fields=[
            ("📐 Planner", f"Entry {price(plan['entry'])} · stop {price(plan['stop'])} ({cpct(-plan['risk_pct'], 0)}) · "
                          f"{exits}", False),
            ("🤨 Skeptic", "\n".join(f"{icon[ok]} {t}" for ok, t in checks), False),
            ("Verdict", f"**{label}** · {action}" + (f"\n{note}" if note else ""), False),
        ],
        footer=FOOTER)


def exit_card(t):
    r = t["result"]
    label = {"stop": "🛑 hit its stop", "target": "🎯 hit its target", "time": "⏰ ran out of time",
             "death_cross": "📉 closed on a death cross"}[t["exit_reason"]]
    tag = "the desk's BUY" if t["verdict"] == "BUY" else f"a trade the desk said {t['verdict']} to (tracked for learning)"
    return card(title=f"🗂️ {t['symbol']} {label} · {cpct(r, 1)}",
                description=(f"{posted_now()}\n\nThis was {tag}, opened {ts(datetime.fromisoformat(t['opened']))} "
                             f"at {price(t['entry'])}, closed at {price(t['exit'])} (fees included)."
                             + (f" 💰 On the desk's Alpaca paper account: **{'+' if t['pl'] >= 0 else '-'}${abs(t['pl']):,.2f}**."
                                if t.get("pl") is not None else
                                (f" On {t['shares']} share(s) fake: **{'+' if r >= 0 else '-'}${abs(r) * t['entry'] * t['shares']:,.2f}**."
                                 if t.get("shares") else
                                 f" On ${STAKE:,} fake: **{'+' if r >= 0 else '-'}${abs(r) * STAKE:,.2f}**.") if t["verdict"] == "BUY" else "")),
                color=GREEN if r > 0 else RED, footer=FOOTER)


def scorecard_card(state, now):
    done = [t for t in state["trades"] if "result" in t]
    def line(v):
        g = [t["result"] for t in done if t["verdict"] == v]
        if not g:
            return "No finished trades yet"
        return (f"{len(g)} trades · won {sum(r > 0 for r in g) / len(g):.0%} · avg {cpct(sum(g) / len(g), 1)} · "
                f"total on ${STAKE:,} each: **{'+' if sum(g) >= 0 else '-'}${abs(sum(g)) * STAKE:,.0f}**")
    open_ = [t for t in state["trades"] if "result" not in t]
    buys = [t["result"] for t in done if t["verdict"] == "BUY"]
    skips = [t["result"] for t in done if t["verdict"] != "BUY"]
    if len(buys) >= 5 and len(skips) >= 5:
        b, s = sum(buys) / len(buys), sum(skips) / len(skips)
        verdict = ("🟢 The skeptic is earning its keep: BUYs beat the ones it passed on" if b > s
                   else "🔴 The skeptic isn't helping yet: the trades it passed on did as well or better")
    else:
        verdict = "Too few finished trades to judge (need 5+ of each)"
    return card(
        title="🗂️ Trading desk scorecard",
        description=f"{posted_now()}\n\nEvery candidate is followed with fake money until its stop, target or {TIME_LIMIT_DAYS} days.",
        color=GRAY,
        fields=[("🟢 BUYs", line("BUY"), False), ("🟡 WAITs", line("WAIT"), False), ("🔴 SKIPs", line("SKIP"), False),
                ("Is the skeptic right?", verdict, False),
                ("Open now", ", ".join(f"{t['symbol']} ({t['verdict']})" for t in open_) or "None", False)],
        footer=FOOTER)


# ===========================================================================
# Following trades with fake money
# ===========================================================================

def settle(t, now):
    """Walk the daily bars after the entry day: stop first (cautious), then target, then the time limit."""
    df = daily_bars(t["symbol"], t["market"])
    if df is None or df.empty:
        return False
    opened = datetime.fromisoformat(t["opened"])
    after = df[df.index.date > opened.date()]
    for day, bar in after.iterrows():
        if bar["Low"] <= t["stop"]:
            t["exit"], t["exit_reason"] = t["stop"], "stop"
        elif t.get("strategy") == "ma_cross":
            continue        # MA trades have no target or time limit: they exit on the death cross
        elif bar["High"] >= t["target"]:
            t["exit"], t["exit_reason"] = t["target"], "target"
        elif (day.to_pydatetime() - opened).days >= TIME_LIMIT_DAYS:
            t["exit"], t["exit_reason"] = float(bar["Close"]), "time"
        else:
            continue
        cost = COST[t["market"]]
        t["result"] = t["exit"] * (1 - cost) / (t["entry"] * (1 + cost)) - 1
        t["closed"] = day.isoformat()
        return True
    return False


# ===========================================================================
# 💰 The desk's own Alpaca PAPER account (fake $1,000, separate from the 🤖 robot's account)
# ===========================================================================

PAPER_URL = "https://paper-api.alpaca.markets"     # fixed on purpose: never the live address
TRADE_SIZE = STAKE         # what a BUY spends on the desk's Alpaca paper account
MIN_ORDER = 10
_broker = {}


def alpaca(method, path, **kw):
    key, secret = os.getenv("ALPACA_DESK_KEY_ID", "").strip(), os.getenv("ALPACA_DESK_SECRET_KEY", "").strip()
    r = requests.request(method, PAPER_URL + path, timeout=20,
                         headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"Alpaca {method} {path} → {r.status_code}: {r.text[:150]}")
    return r.json() if r.text else None


def broker_ready():
    """True if the desk's paper keys are set AND belong to a paper account ('PA...'). Checked once per run."""
    if "ok" not in _broker:
        _broker["ok"] = False
        if os.getenv("ALPACA_DESK_KEY_ID", "").strip():
            try:
                acct = alpaca("GET", "/v2/account")
                _broker["ok"] = str(acct.get("account_number", "")).startswith("PA")
                if not _broker["ok"]:
                    print("  desk: NOT a paper account; refusing to trade")
            except Exception as e:
                print(f"  desk: Alpaca not reachable ({str(e)[:80]})")
    return _broker["ok"]


def alpaca_symbol(sym, market):
    return f"{sym}/USD" if market == "crypto" else sym


def place_buy(t):
    """Buy TRADE_SIZE on the desk's paper account. Returns a short note for the card."""
    if not broker_ready():
        return "Not connected to Alpaca yet: tracked on paper only."
    sym = alpaca_symbol(t["symbol"], t["market"])
    try:
        a = alpaca("GET", f"/v2/assets/{quote_plus(sym)}")
        if not a.get("tradable"):
            raise RuntimeError
    except Exception:
        return f"{sym} isn't tradable on Alpaca: tracked on paper only."
    cash = float(alpaca("GET", "/v2/account")["cash"])
    if t.get("shares"):                # MA trades buy whole shares (ma_cross.yaml trade_size)
        cost = t["shares"] * t["entry"]
        if cost * 1.02 > cash:
            return f"Not enough cash for {t['shares']} share(s) (${cost:,.0f} needed, ${cash:,.2f} left): tracked on paper only."
        o = alpaca("POST", "/v2/orders", json={"symbol": sym, "qty": str(t["shares"]), "side": "buy",
                                             "type": "market", "time_in_force": "day"})
        t["alpaca"] = {"symbol": sym, "pos": sym, "shares": t["shares"], "order_id": o.get("id")}
        return f"💰 **Bought {t['shares']} share(s)** (about ${cost:,.0f}) on the desk's Alpaca paper account."
    size = round(min(TRADE_SIZE, cash), 2)
    if size < MIN_ORDER:
        return f"Out of cash (${cash:,.2f} left): tracked on paper only."
    o = alpaca("POST", "/v2/orders", json={"symbol": sym, "notional": str(size), "side": "buy", "type": "market",
                                         "time_in_force": "gtc" if t["market"] == "crypto" else "day"})
    t["alpaca"] = {"symbol": sym, "pos": sym.replace("/", ""), "notional": size, "order_id": o.get("id")}
    return f"💰 **Bought ${size:,.0f}** on the desk's Alpaca paper account (${cash - size:,.0f} cash left)."


def live_exits(desk, now):
    """For trades held on Alpaca: sell at the stop, the target, or the time limit, using the live price."""
    out = []
    held = [t for t in desk["trades"] if "result" not in t and t.get("alpaca")]
    if not held or not broker_ready():
        return out
    positions = {p["symbol"]: p for p in alpaca("GET", "/v2/positions")}
    for t in held:
        p = positions.get(t["alpaca"]["pos"])
        if not p:
            continue        # order not filled yet (or sold by hand)
        px = float(p["current_price"])
        age = (now - datetime.fromisoformat(t["opened"])).days
        if t.get("strategy") == "ma_cross":
            why = "stop" if px <= t["stop"] else None     # otherwise it waits for the death cross
        else:
            why = "stop" if px <= t["stop"] else "target" if px >= t["target"] else "time" if age >= TIME_LIMIT_DAYS else None
        if not why:
            continue
        sell(t)
        t.update(exit=px, exit_reason=why, result=float(p["unrealized_plpc"]), closed=now.isoformat(),
                 pl=float(p["unrealized_pl"]))
        out.append(exit_card(t))
    return out


def sell(t):
    """Sell what this trade bought: MA trades only their own shares (never short), others the whole position."""
    a = t["alpaca"]
    alpaca("DELETE", f"/v2/positions/{a['pos']}", params={"qty": str(a["shares"])} if a.get("shares") else None)


def close_ma(desk_state, sym, px, now, qty, dry_run, why):
    """Death cross: close every open MA trade in this symbol. Returns exit cards."""
    out = []
    for t in desk_state.get("trades", []):
        if t.get("strategy") != "ma_cross" or t["symbol"] != sym or "result" in t:
            continue
        pl = None
        if t.get("alpaca") and not dry_run and broker_ready():
            try:
                p = alpaca("GET", f"/v2/positions/{sym}")
                held = int(float(p["qty"]))
                if held >= t["alpaca"]["shares"]:
                    px = float(p["current_price"])
                    pl = (px - float(p["avg_entry_price"])) * t["alpaca"]["shares"]
                    sell(t)
            except Exception as e:
                print(f"  desk: couldn't sell {sym} on the death cross ({str(e)[:80]})")
        t.update(exit=px, exit_reason="death_cross", closed=now.isoformat(),
                 result=px * (1 - COST["stocks"]) / (t["entry"] * (1 + COST["stocks"])) - 1)
        if pl is not None:
            t["pl"] = pl
        out.append(exit_card(t))
        print(f"  desk: {sym} MA trade closed on {why}")
    return out


def account_line():
    if not broker_ready():
        return None
    a = alpaca("GET", "/v2/account")
    eq, start = float(a["equity"]), float(a.get("last_equity") or a["equity"])
    return eq, float(a["cash"]), eq / 1000 - 1


def recap_card(desk, now):
    """📊 End-of-day recap: what the desk looked at today, what it did, and the $1,000 account."""
    today = now.date().isoformat()
    rev = [t for t in desk["trades"] if t["opened"][:10] == today]
    closed = [t for t in desk["trades"] if t.get("closed", "")[:10] == today]
    by = {v: [t["symbol"] + (" (📈 MA)" if t.get("strategy") == "ma_cross" else "") for t in rev if t["verdict"] == v]
          for v in ("BUY", "WAIT", "SKIP")}
    fields = [("Reviewed today", f"**{len(rev)}** finds · 🟢 {len(by['BUY'])} BUY · 🟡 {len(by['WAIT'])} WAIT · "
                                 f"🔴 {len(by['SKIP'])} SKIP", False)]
    for v, icon in (("BUY", "🟢"), ("WAIT", "🟡"), ("SKIP", "🔴")):
        if by[v]:
            fields.append((f"{icon} {v}", ", ".join(by[v])[:1000], False))
    if closed:
        fields.append(("Closed today", "\n".join(f"{t['symbol']} ({t['verdict']}): {cpct(t['result'], 1)}" for t in closed), False))
    acct = None
    try:
        acct = account_line()
    except Exception:
        pass
    if acct:
        eq, cash, total = acct
        fields.append(("💰 Desk's paper account", f"**${eq:,.2f}** (started at $1,000 · {cpct(total, 1)}) · cash ${cash:,.2f}", False))
        try:
            pos = alpaca("GET", "/v2/positions")
            if pos:
                fields.append(("Holding", "\n".join(f"{p['symbol']}: ${float(p['market_value']):,.2f} "
                                                    f"({cpct(float(p['unrealized_plpc']), 1)})" for p in pos), False))
        except Exception:
            pass
    quiet = ("\n\n_No BUYs today: the skeptic's tested rule keeps the desk in cash while Bitcoin is below its "
             "200-day average, and stock finds have no tested edge. Sitting out is a position._") if not by["BUY"] else ""
    return card(title=f"📊 Desk daily recap · {now:%a %b %d}", description=posted_now() + quiet,
                color=GRAY, fields=fields, footer=FOOTER)


# ===========================================================================
# The desk
# ===========================================================================

def write_journal(trades):
    """Add new trades to the journal and update closed ones. Rows are never deleted."""
    rows = {}
    if os.path.exists(JOURNAL):
        with open(JOURNAL, newline="") as f:
            rows = {r["id"]: r for r in csv.DictReader(f)}
    before = dict(rows)
    for t in trades:
        tid = f"{t['opened']}|{t['symbol']}"
        j = t.get("journal", {})
        old = rows.get(tid, {})
        row = {**old, "id": tid, "opened": t["opened"], "symbol": t["symbol"], "market": t["market"],
               "strategy": t.get("strategy") or "scanner", "verdict": t["verdict"],
               "entry": round(t["entry"], 6), "stop": round(t["stop"], 6), "target": round(t["target"], 6),
               "on_alpaca": "yes" if t.get("alpaca") else "no",
               "status": "closed" if "result" in t else "open"}
        for k, v in j.items():
            row[k] = "" if v is None else v
        if "result" in t:
            row.update(closed=t.get("closed", ""), exit=round(t["exit"], 6), exit_reason=t.get("exit_reason", ""),
                       result_pct=round(t["result"] * 100, 2),
                       pl_usd="" if t.get("pl") is None else round(t["pl"], 2))
        rows[tid] = {k: str(row.get(k, "")) for k in JOURNAL_COLS}   # strings, so "unchanged" compares true
    if rows == before:
        return False
    os.makedirs(os.path.dirname(JOURNAL), exist_ok=True)
    with open(JOURNAL, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=JOURNAL_COLS)
        w.writeheader()
        w.writerows(sorted(rows.values(), key=lambda r: r["opened"]))
    return True


def add_to_inbox(state, c):
    """Called by the scout (market_scan / surges) for each new find."""
    c = dict(c)
    c["time"] = (c.get("time") or datetime.now(timezone.utc))
    c["time"] = c["time"].isoformat() if hasattr(c["time"], "isoformat") else str(c["time"])
    state.setdefault("desk", {}).setdefault("inbox", []).append(c)


def run(state, now, dry_run=False):
    desk = state.setdefault("desk", {})
    desk.setdefault("inbox", [])
    desk.setdefault("trades", [])
    desk.setdefault("reviewed", {})
    cards, exits = [], []

    # Close finished trades: Alpaca-held ones at the live price, the rest from daily bars
    try:
        exits += live_exits(desk, now)
    except Exception as e:
        print(f"  desk: live exit check failed ({str(e)[:80]})")
    for t in [t for t in desk["trades"] if "result" not in t and not t.get("alpaca")]:
        try:
            if settle(t, now):
                exits.append(exit_card(t))
        except Exception as e:
            print(f"  desk: couldn't check {t['symbol']} ({type(e).__name__})")

    # Review new finds (one per symbol, cooldown of a few days)
    moods = {}
    seen_now = set()
    for c in desk["inbox"]:
        key = f"{c['market']}:{c['symbol']}" + (f":{c['strategy']}" if c.get("strategy") else "")
        last = desk["reviewed"].get(key)
        if key in seen_now or (last and now - datetime.fromisoformat(last) < timedelta(days=REVIEW_COOLDOWN_DAYS)):
            continue
        seen_now.add(key)
        try:
            c["time"] = datetime.fromisoformat(c["time"])
            df = daily_bars(c["symbol"], c["market"])
            if df is None or len(df) < 20:
                continue
            plan = planner(c, df)
            news = reporter(c)
            if c["market"] not in moods:
                moods[c["market"]] = market_mood(c["market"])
            open_buys = sum(1 for t in desk["trades"] if "result" not in t and t["verdict"] == "BUY")
            verdict, checks = skeptic(c, news, plan, open_buys, moods[c["market"]])
        except Exception as e:
            print(f"  desk: couldn't review {c['symbol']} ({type(e).__name__}: {e})")
            continue
        t = {"symbol": c["symbol"], "market": c["market"], "verdict": verdict,
             "opened": now.isoformat(), "entry": plan["entry"], "stop": plan["stop"], "target": plan["target"]}
        if c.get("strategy"):
            t.update(strategy=c["strategy"], shares=c.get("shares"))
        t["journal"] = {   # what the desk knew when it decided, for the permanent journal
            "scout": c.get("why", ""), "risk_pct": round(plan["risk_pct"], 4), "change": round(c["change"], 4),
            "vol_ratio": round(c["vol_ratio"], 2), "dollar_vol_m": round(c["dollar_vol"] / 1e6, 1),
            "market_mood": None if moods[c["market"]] is None else round(moods[c["market"]], 4),
            "news_count": len(news["news"]), "catalysts": "; ".join(l for l, _ in news["catalysts"]),
            "passed": " | ".join(x for ok, x in checks if ok is True),
            "deal_breakers": " | ".join(x for ok, x in checks if ok is False),
            "worries": " | ".join(x for ok, x in checks if ok is None)}
        note = None
        if verdict == "BUY" and not dry_run:
            try:
                note = place_buy(t)
            except Exception as e:
                note = f"Order failed ({str(e)[:80]}): tracked on paper only."
        cards.append(desk_card(c, news, plan, verdict, checks, note))
        desk["reviewed"][key] = now.isoformat()
        desk["trades"].append(t)
        print(f"  desk: {c['symbol']} → {verdict}")
    desk["inbox"] = []

    # 📊 Daily recap, first run after the US close (21:00 UTC = 4pm New York in winter)
    if now.hour >= 21 and desk.get("recap_day") != now.date().isoformat():
        cards.append(recap_card(desk, now))
        desk["recap_day"] = now.date().isoformat()

    # Monday scorecard (first run after 13:00 UTC)
    week = now.strftime("%G-W%V")
    if now.weekday() == 0 and now.hour >= 13 and desk.get("scorecard_week") != week and desk["trades"]:
        cards.append(scorecard_card(desk, now))
        desk["scorecard_week"] = week

    # 📒 Permanent journal (before trimming memory, so nothing is lost)
    if not dry_run:
        try:
            if write_journal(desk["trades"]):
                print("  desk: journal updated")
        except Exception as e:
            print(f"  desk: journal write failed ({type(e).__name__}: {e})")

    # Keep memory small
    cutoff = (now - timedelta(days=90)).isoformat()
    desk["trades"] = [t for t in desk["trades"] if "result" not in t or t.get("closed", "") >= cutoff]
    desk["reviewed"] = {k: v for k, v in desk["reviewed"].items() if v >= (now - timedelta(days=14)).isoformat()}

    # One message per desk card (each is big; Discord caps a message at 6,000 characters of cards)
    for c in cards:
        send_cards([c], dry_run=dry_run, webhook=DESK_WEBHOOK)
    if exits:
        send_cards(exits, dry_run=dry_run, webhook=DESK_WEBHOOK, content="🗂️ **Desk trades closed**")
