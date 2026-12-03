"""Python calculations for one continuous, finalized candle series."""
import numpy as np
import pandas as pd

PERIODS = (7, 14, 28, 99)


def seeded_ewm(series, period, alpha):
    values = series.dropna()
    if len(values) < period:
        return pd.Series(dtype=float)
    seed = pd.Series([values.iloc[:period].mean()], index=values.index[period - 1:period])
    return pd.concat([seed, values.iloc[period:]]).ewm(alpha=alpha, adjust=False).mean()


def ema(series, period):
    return seeded_ewm(series, period, 2 / (period + 1))


def indicators(closes):
    close = pd.Series(closes, dtype=float)
    delta = close.diff()
    gain = seeded_ewm(delta.clip(lower=0), 14, 1 / 14)
    loss = seeded_ewm(-delta.clip(upper=0), 14, 1 / 14)
    relative = gain / loss
    rsi = (100 - 100 / (1 + relative)).mask((gain == 0) & (loss == 0), 50)
    macd = (ema(close, 12) - ema(close, 26)).dropna()
    signal = ema(macd, 9)
    series = {f'EMA{n}': ema(close, n) for n in PERIODS}
    series.update({f'SMA{n}': close.rolling(n).mean() for n in (*PERIODS, 20, 50, 200)})
    series.update(RSI14=rsi, MACD_12_26=macd, MACD_signal9=signal, MACD_histogram=macd - signal)
    return {name: float(s.iloc[-1]) if len(s) and np.isfinite(s.iloc[-1]) else None
            for name, s in series.items()}


def trade_profile(prices, quantities, signs):
    prices = np.asarray(prices, dtype=float)
    quantities = np.asarray(quantities, dtype=float)
    cumulative = np.cumsum(quantities * np.asarray(signs))
    if prices.min() == prices.max():
        bins = [[float(prices[0]), float(prices[0]), float(quantities.sum())]]
    else:
        volume, edges = np.histogram(prices, bins=24, weights=quantities)
        bins = [[float(lo), float(hi), float(v)] for lo, hi, v in zip(edges, edges[1:], volume)]
    return dict(cvd=float(cumulative[-1]), cvd_series=cumulative.tolist(), vpvr_bins=bins)
