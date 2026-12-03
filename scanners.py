"""
"Unusual activity" scanners.

Each scanner looks at price/volume data and returns True on the bars where something
unusual happened. Like the strategies, every calculation uses ONLY past and current
data, never the future.

These are not predictions. The event study (scanner_study.py) measures whether these
events were actually followed by bigger-than-normal moves.
"""

import pandas as pd


def volume_spike(df, multiple=4.0, lookback=20, intraday=True):
    """
    Volume this bar is at least `multiple` × its usual level.

    "Usual" = the median volume at the SAME hour of day over the previous `lookback` days.
    Comparing like with like matters: stock volume is always huge in the first and last
    hour of trading, which would otherwise look like a "spike" every single day.
    """
    vol = df["Volume"].astype(float)
    slot = df.index.hour if intraday else pd.Series(0, index=df.index)
    usual = vol.groupby(slot).transform(
        lambda s: s.shift(1).rolling(lookback, min_periods=lookback // 2).median())
    return (vol >= multiple * usual) & (usual > 0)


def volatility_squeeze(df, window=20, lookback=180, pct=0.10):
    """
    The price has been unusually calm: its recent trading range (high to low over
    `window` bars, as a % of price) is in the calmest `pct` of the last `lookback` bars.
    Only the FIRST bar of each squeeze counts as an event.
    """
    width = (df["High"].rolling(window).max() - df["Low"].rolling(window).min()) / df["Close"]
    calm_level = width.rolling(lookback, min_periods=lookback // 2).quantile(pct).shift(1)
    squeezed = width <= calm_level
    return squeezed & ~squeezed.shift(1, fill_value=False)


def breakout_with_volume(df, bars=30, vol_multiple=2.0):
    """Close above the previous `bars`-bar high, on at least `vol_multiple` × average volume."""
    prev_high = df["High"].rolling(bars).max().shift(1)
    avg_vol = df["Volume"].rolling(20).mean().shift(1)
    return (df["Close"] > prev_high) & (df["Volume"] >= vol_multiple * avg_vol)


def high52_with_volume(df, bars=252, vol_multiple=2.0):
    """
    New 52-week high on heavy volume: close above the highest high of the previous `bars`
    bars (252 trading days for stocks; pass 365 for crypto, which trades every day),
    on at least `vol_multiple` × the 20-day average volume.
    """
    prev_high = df["High"].rolling(bars, min_periods=int(bars * 0.9)).max().shift(1)
    avg_vol = df["Volume"].rolling(20).mean().shift(1)
    return (df["Close"] > prev_high) & (df["Volume"] >= vol_multiple * avg_vol)


def volume_ratio(df):
    """Today's volume ÷ the 20-day average before it (2.0 = twice the usual)."""
    return df["Volume"] / df["Volume"].rolling(20).mean().shift(1)


def breakout_without_volume(df, bars=30, vol_multiple=2.0):
    """The comparison group: breakouts that happened on ordinary volume."""
    prev_high = df["High"].rolling(bars).max().shift(1)
    avg_vol = df["Volume"].rolling(20).mean().shift(1)
    return (df["Close"] > prev_high) & (df["Volume"] < vol_multiple * avg_vol)
