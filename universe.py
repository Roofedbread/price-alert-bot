"""
The "whole market" universe: S&P 500 stocks + the most-traded coins on Coinbase.
Also downloads daily price history for all of them (free sources).

Used by market_study.py (testing) and copied to price-alert-bot for live scans.
"""

import io
import os
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
import yfinance as yf

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "data")
HEADERS = {"User-Agent": "Mozilla/5.0 (price-alert-bot market scanner)"}

# Coins that are meant to stay at $1 (or track another coin): nothing to scan
STABLE_OR_WRAPPED = {"USDT", "USDC", "DAI", "PYUSD", "EURC", "GUSD", "USDS", "FDUSD", "TUSD", "PAX",
                     "USDP", "RLUSD", "LUSD", "GYEN", "WBTC", "CBBTC", "CBETH", "WETH", "STETH", "WSTETH"}


# ---------------------------------------------------------------------------
# Who's in the universe
# ---------------------------------------------------------------------------

def sp500():
    """S&P 500 tickers in Yahoo's spelling (BRK.B -> BRK-B), with name and sector."""
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, "sp500.csv")
    fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < 7 * 86400
    if not fresh:
        try:
            r = requests.get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
                             headers=HEADERS, timeout=20)
            r.raise_for_status()
            t = pd.read_html(io.StringIO(r.text))[0]
            t = t.rename(columns={"Symbol": "symbol", "Security": "name", "GICS Sector": "sector"})
            t["symbol"] = t["symbol"].str.replace(".", "-", regex=False)
            t[["symbol", "name", "sector"]].to_csv(path, index=False)
        except Exception as e:
            if not os.path.exists(path):
                raise
            print(f"  (couldn't refresh S&P 500 list, using saved copy: {e})")
    return pd.read_csv(path)


def top_crypto(n=100):
    """The n most-traded coins on Coinbase (by 30-day dollar volume), excluding stablecoins."""
    products = requests.get("https://api.exchange.coinbase.com/products", headers=HEADERS, timeout=20).json()
    stats = requests.get("https://api.exchange.coinbase.com/products/stats", headers=HEADERS, timeout=30).json()
    rows = []
    for p in products:
        base = p["base_currency"]
        if (p["quote_currency"] != "USD" or p["status"] != "online" or p.get("trading_disabled")
                or base in STABLE_OR_WRAPPED):
            continue
        s = stats.get(p["id"], {})
        try:
            dollar_vol = float(s["stats_30day"]["volume"]) * float(s["stats_24hour"]["last"])
        except (KeyError, TypeError, ValueError):
            continue
        rows.append({"symbol": base, "name": base, "dollar_volume_30d": dollar_vol})
    df = pd.DataFrame(rows).sort_values("dollar_volume_30d", ascending=False)
    return df.head(n).reset_index(drop=True)


# ---------------------------------------------------------------------------
# Price history
# ---------------------------------------------------------------------------

def stock_history(symbols, period="2y", retries=2):
    """
    Daily bars for many stocks at once. Returns {symbol: DataFrame(Open, High, Low, Close, Volume)}.
    Yahoo's free data sometimes drops a few tickers from a big batch, so missing ones are retried.
    """
    out, todo = {}, list(symbols)
    for attempt in range(retries + 1):
        if not todo:
            break
        if attempt:
            time.sleep(3)
        raw = yf.download(todo, period=period, interval="1d", group_by="ticker",
                          auto_adjust=True, threads=True, progress=False)
        for s in todo:
            try:
                df = raw[s].dropna(subset=["Close"]) if len(todo) > 1 or isinstance(raw.columns, pd.MultiIndex) \
                    else raw.dropna(subset=["Close"])
            except KeyError:
                continue
            if len(df) > 30:
                df.index = (pd.to_datetime(df.index).tz_localize("America/New_York").tz_convert("UTC")
                            if df.index.tz is None else df.index.tz_convert("UTC"))
                out[s] = df[["Open", "High", "Low", "Close", "Volume"]]
        todo = [s for s in todo if s not in out]
    if todo:
        print(f"  (no data for {len(todo)} stocks: {', '.join(todo[:10])}{'...' if len(todo) > 10 else ''})")
    return out


def crypto_history(symbol, days=730):
    """Daily bars for one coin from Coinbase (300 per request, so we page backwards)."""
    # Never ask for the future: Coinbase fills it with fake zero-volume "placeholder" candles.
    now = datetime.now(timezone.utc)
    end = now
    start_limit = end - timedelta(days=days)
    frames = []
    while end > start_limit:
        start = max(start_limit, end - timedelta(days=300))
        r = requests.get(f"https://api.exchange.coinbase.com/products/{symbol}-USD/candles",
                         params={"granularity": 86400, "start": start.isoformat(), "end": end.isoformat()},
                         headers=HEADERS, timeout=20)
        if r.status_code == 429:          # rate limited: wait and retry
            time.sleep(2)
            continue
        r.raise_for_status()
        data = r.json()
        if not data:
            break
        frames.append(pd.DataFrame(data, columns=["t", "Low", "High", "Open", "Close", "Volume"]))
        end = start
        time.sleep(0.15)                   # stay well under Coinbase's public rate limit
    if not frames:
        return None
    df = pd.concat(frames).drop_duplicates("t").sort_values("t")
    df.index = pd.to_datetime(df["t"], unit="s", utc=True)
    df = df[df.index <= now]                                  # belt and braces: no future candles
    return df[["Open", "High", "Low", "Close", "Volume"]].astype(float)


def completed_days(df, kind, now=None):
    """
    Only days that have FINISHED (+10 min for data to settle), so a half-finished day can't
    trigger a hit. Crypto days end at midnight UTC; stock days at the 4pm New York close.
    """
    now = now or datetime.now(timezone.utc)
    if kind == "crypto":
        ends = df.index + pd.Timedelta(days=1)
    else:
        ny = df.index.tz_convert("America/New_York")
        ends = (ny.normalize() + pd.Timedelta(hours=16)).tz_convert("UTC")
    return df[ends + pd.Timedelta(minutes=10) <= now]


def cached_crypto_history(symbol, days=730, max_age_hours=12):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"cb_{symbol}_1d_{days}.csv")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age_hours * 3600:
        return pd.read_csv(path, index_col=0, parse_dates=True)
    df = crypto_history(symbol, days)
    if df is not None:
        df.to_csv(path)
    return df
