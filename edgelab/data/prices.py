from dataclasses import dataclass

import pandas as pd


@dataclass
class PricePanel:
    """Daily OHLCV-style panel: index = dates, columns = tickers."""
    open: pd.DataFrame
    close: pd.DataFrame
    volume: pd.DataFrame

    @property
    def dates(self):
        return self.close.index

    def upto(self, asof) -> "PricePanel":
        """Everything known as of the close on `asof` -- the only view signals get."""
        return PricePanel(self.open.loc[:asof], self.close.loc[:asof], self.volume.loc[:asof])

    def returns(self) -> pd.DataFrame:
        return self.close.pct_change(fill_method=None)


BATCH_SIZE = 100   # one request for ~600 names is more likely to be throttled or come back incomplete


def _download_batch(yf, tickers, start, end) -> pd.DataFrame:
    """One yfinance request; columns are always a (field, ticker) MultiIndex. Empty on any failure."""
    try:
        df = yf.download(tickers, start=start, end=end, auto_adjust=True, progress=False,
                         group_by="column", threads=True)
    except Exception as e:                                   # a failed batch is retried, never fatal on its own
        print(f"  ! price download failed for {len(tickers)} tickers: {type(e).__name__}")
        return pd.DataFrame()
    if df is None or df.empty:
        return pd.DataFrame()
    if not isinstance(df.columns, pd.MultiIndex):           # single ticker
        df.columns = pd.MultiIndex.from_product([df.columns, [tickers[0]]])
    return df


def _got(df: pd.DataFrame) -> set:
    """Tickers that came back with at least one close."""
    if df.empty or "Close" not in df.columns.get_level_values(0):
        return set()
    close = df["Close"]
    return set(close.columns[close.notna().any()])


def _download_batches(yf, tickers, start, end, batch_size) -> list:
    return [_download_batch(yf, tickers[i:i + batch_size], start, end) for i in range(0, len(tickers), batch_size)]


def load_yfinance(tickers, start, end=None, batch_size=BATCH_SIZE) -> PricePanel:
    """Free daily data via yfinance (pip install yfinance). Fine for research, not for production.
    Prices are adjusted for splits and dividends, so levels change over time: never compare a stored price
    with a freshly downloaded one (the tournament re-reads both ends of a trade from the same panel).

    Downloads in batches of `batch_size`, then retries the tickers that came back with no prices once.
    Tickers still missing after the retry are listed, not retried again."""
    import yfinance as yf

    tickers = list(dict.fromkeys(tickers))                   # de-duplicate, keep order
    empty = pd.DataFrame()
    if not tickers:
        return PricePanel(empty, empty, empty)
    frames = _download_batches(yf, tickers, start, end, batch_size)
    got = set().union(*(_got(f) for f in frames))
    missing = [t for t in tickers if t not in got]
    if missing:
        retry = _download_batches(yf, missing, start, end, batch_size)
        frames += retry
        got |= set().union(*(_got(f) for f in retry))
        still = [t for t in tickers if t not in got]
        if still:
            shown = ", ".join(still[:20]) + (f" and {len(still) - 20} more" if len(still) > 20 else "")
            print(f"  ! no prices for {len(still)} of {len(tickers)} tickers after one retry: {shown}")
    # Each ticker is kept from the first batch that returned it, so no ticker ever mixes two downloads.
    parts, seen = [], set()
    for f in frames:
        keep_t = [t for t in _got(f) if t not in seen]
        if keep_t:
            seen |= set(keep_t)
            parts.append(f.loc[:, f.columns.get_level_values(1).isin(keep_t)])
    if not parts:
        return PricePanel(empty, empty, empty)
    df = pd.concat(parts, axis=1).sort_index().sort_index(axis=1)
    df = df[df["Close"].notna().any(axis=1)]                 # drop days on which nothing traded
    keep = df["Close"].columns[df["Close"].notna().sum() > 1]   # newly listed stocks have little history: keep them
    return PricePanel(df["Open"][keep], df["Close"][keep], df["Volume"][keep])
