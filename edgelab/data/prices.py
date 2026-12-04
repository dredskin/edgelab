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


SETTLED_AFTER = pd.Timedelta(hours=18)   # 6 p.m. New York: the US close (4 p.m.) plus time for daily bars to settle


def drop_unfinished_session(panel: PricePanel, now=None) -> tuple:
    """Remove today's bar if the US trading day is not over yet.

    During market hours the price feed already returns a row for today, built from midday prices. Treating
    it as a finished session would record picks, risk readings and marks from half a day's data. Returns
    (panel, dropped_date or None). `now` is a New York wall-clock time; it defaults to the current one."""
    if panel.close.empty:
        return panel, None
    now = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="America/New_York").tz_localize(None)
    last = panel.dates[-1]
    if last.normalize() == now.normalize() and now < last.normalize() + SETTLED_AFTER:
        return panel.upto(panel.dates[-2]) if len(panel.dates) > 1 else PricePanel(*(f.iloc[:0] for f in (
            panel.open, panel.close, panel.volume))), last
    return panel, None


BATCH = 100        # tickers per download request: large single requests are the ones Yahoo throttles or truncates


def _download(yf, tickers, start, end) -> pd.DataFrame:
    try:
        df = yf.download(tickers, start=start, end=end, auto_adjust=True, progress=False, group_by="column",
                         threads=True)
    except Exception as e:                                  # one failed batch must not sink the whole panel
        print(f"  prices: a download batch of {len(tickers)} failed ({type(e).__name__}); retrying its stocks")
        return pd.DataFrame()
    if df is None or df.empty:
        return pd.DataFrame()
    if not isinstance(df.columns, pd.MultiIndex):           # single ticker
        df.columns = pd.MultiIndex.from_product([df.columns, [tickers[0]]])
    return df[[c for c in ("Open", "Close", "Volume") if c in df.columns.get_level_values(0)]]


def load_yfinance(tickers, start, end=None) -> PricePanel:
    """Free daily data via yfinance (pip install yfinance). Fine for research, not for production.
    Prices are adjusted for splits and dividends, so levels change over time: never compare a stored price
    with a freshly downloaded one (the tournament re-reads both ends of a trade from the same panel).
    Downloads in batches of BATCH; stocks that come back empty are asked for once more, also in batches of
    BATCH. All batches belong to the same run, so the panel is still one consistent download."""
    import yfinance as yf

    tickers = list(dict.fromkeys(tickers))
    empty = pd.DataFrame()
    if not tickers:
        return PricePanel(empty, empty, empty)
    parts = [_download(yf, tickers[k:k + BATCH], start, end) for k in range(0, len(tickers), BATCH)]
    parts = [p for p in parts if not p.empty and "Close" in p.columns.get_level_values(0)]
    got = {c for p in parts for c in p["Close"].columns[p["Close"].notna().sum() > 1]}
    missing = [t for t in tickers if t not in got]
    if missing and len(missing) < len(tickers):              # a retry is pointless when nothing came back at all
        for k in range(0, len(missing), BATCH):              # the retry is batched too: never one big request
            retry = _download(yf, missing[k:k + BATCH], start, end)
            if not retry.empty and "Close" in retry.columns.get_level_values(0):
                parts.append(retry)
                got |= set(retry["Close"].columns[retry["Close"].notna().sum() > 1])
    still = [t for t in tickers if t not in got]
    if still:                                                # logged, not retried again (owner rule, 2026-11-30)
        print(f"  prices: {len(still)} stock(s) missing after one retry: {', '.join(still[:20])}"
              + (" ..." if len(still) > 20 else ""))
    if not parts:
        return PricePanel(empty, empty, empty)
    df = pd.concat(parts, axis=1)
    df = df.loc[:, ~df.columns.duplicated(keep="last")]       # a retried stock replaces its empty first attempt
    df = df.sort_index()
    df = df[df["Close"].notna().any(axis=1)]                 # drop days on which nothing traded
    keep = df["Close"].columns[df["Close"].notna().sum() > 1]   # newly listed stocks have little history: keep them
    return PricePanel(df["Open"][keep], df["Close"][keep], df["Volume"][keep])
