# NOTE: copy of strategy-lab/strategies.py so live signals use the exact same rules as the backtest.
# If you change the rules there, copy the file here again.
"""
Trading strategies.

Each strategy looks at the price table and returns a POSITION for every bar:
    1 = "I want to own it after this bar closes"
    0 = "I want to be out (in cash) after this bar closes"

IMPORTANT, no peeking at the future: every calculation here only uses prices
up to and including the current bar. The backtest engine then applies the
position starting from the NEXT bar. If a strategy could see tomorrow's price,
its results would look amazing and be completely fake ("lookahead bias").
"""

import numpy as np
import pandas as pd


def buy_hold(df):
    """The baseline: buy on day one and never sell."""
    return pd.Series(1.0, index=df.index)


def range_breakout(df, entry_bars=30, exit_bars=30):
    """
    Buy when the close is above the highest high of the previous `entry_bars` bars.
    Sell when the close is below the lowest low of the previous `exit_bars` bars.
    """
    # .shift(1) = "the previous N bars, NOT including today" (today can't break its own high)
    prev_high = df["High"].rolling(entry_bars).max().shift(1)
    prev_low = df["Low"].rolling(exit_bars).min().shift(1)

    signal = pd.Series(np.nan, index=df.index)
    signal[df["Close"] > prev_high] = 1.0   # breakout up: get in
    signal[df["Close"] < prev_low] = 0.0    # breakdown: get out
    # Between signals, keep doing whatever we did last ("forward fill"). Start in cash.
    return signal.ffill().fillna(0.0)


def ma_cross(df, fast=50, slow=200):
    """Own it while the fast moving average is above the slow one."""
    if fast >= slow:
        return pd.Series(0.0, index=df.index)  # makes no sense, skip
    fast_ma = df["Close"].rolling(fast).mean()
    slow_ma = df["Close"].rolling(slow).mean()
    # Before there's enough history for the slow average, it's NaN, so the comparison is False (= out).
    return (fast_ma > slow_ma).astype(float)


def rsi(close, period=14):
    """
    RSI (Relative Strength Index): a 0-100 score of how strong recent gains were
    compared to recent losses. Below 30 is usually called "oversold".
    Uses Wilder's smoothing, the standard way to calculate it.
    """
    change = close.diff()
    gains = change.clip(lower=0)
    losses = -change.clip(upper=0)
    avg_gain = gains.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = losses.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(100)  # no losses at all = RSI 100


def rsi_dip(df, period=14, buy_below=30, sell_above=55):
    """Buy when RSI drops below `buy_below`. Sell once it recovers above `sell_above`."""
    r = rsi(df["Close"], period)
    signal = pd.Series(np.nan, index=df.index)
    signal[r < buy_below] = 1.0
    signal[r > sell_above] = 0.0
    return signal.ffill().fillna(0.0)


STRATEGIES = {
    "range_breakout": range_breakout,
    "ma_cross": ma_cross,
    "rsi_dip": rsi_dip,
}
