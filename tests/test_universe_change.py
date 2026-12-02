"""Widening the universe (2026-11-30) must not change what the risk gauge means, lose SEC filings of companies
with several tickers, or let one throttled price request blank out part of the panel."""
import copy
import sys
import types
from pathlib import Path

import numpy as np
import pandas as pd

from edgelab.config import load_config
from edgelab.data.edgar import EdgarClient
from edgelab.runner import Runner, universe_fingerprint
from edgelab.synthetic import build_world

ROOT = Path(__file__).resolve().parents[1]


# ---------- fragility history is re-measured when the universe changes ----------

def _frag_rows(run):
    return run.db.execute("SELECT date, corr, vol, illiq FROM fragility ORDER BY date").fetchall()


def test_fragility_history_remeasured_when_universe_changes(tmp_path):
    cfg = copy.deepcopy(load_config(ROOT / "config.yaml"))
    cfg["risk"]["fragility"]["warm_sessions"] = 60
    panel, _, _ = build_world(n_tickers=40, n_days=120, seed=3)
    db = str(tmp_path / "e.db")
    small = list(panel.close.columns[:10])
    i = len(panel.dates) - 1

    run = Runner(cfg, [], None, db)
    run.restore(panel, i, universe=small)
    assert run.remeasured == 0                       # nothing stored yet: nothing to drop
    first = _frag_rows(run)
    assert first

    # same universe, fresh process: history is kept as it is
    run = Runner(cfg, [], None, db)
    run.restore(panel, i, universe=list(reversed(small)))   # order does not matter
    assert run.remeasured == 0 and _frag_rows(run) == first

    # different universe: every stored reading is dropped, then re-measured over the same span
    run = Runner(cfg, [], None, db)
    run.restore(panel, i, universe=list(panel.close.columns))
    assert run.remeasured == len(first)
    again = _frag_rows(run)
    assert [r[0] for r in again] == [r[0] for r in first]
    fp = run.db.execute("SELECT value FROM meta WHERE key='fragility_universe'").fetchone()[0]
    assert fp == universe_fingerprint(panel.close.columns)


def test_existing_database_without_fingerprint_is_remeasured_once(tmp_path):
    """The PC's database predates the fingerprint: its 40-stock readings must not be ranked against new ones."""
    cfg = copy.deepcopy(load_config(ROOT / "config.yaml"))
    cfg["risk"]["fragility"]["warm_sessions"] = 40
    panel, _, _ = build_world(n_tickers=20, n_days=80, seed=4)
    db = str(tmp_path / "e.db")
    i = len(panel.dates) - 1
    Runner(cfg, [], None, db).restore(panel, i)              # old behaviour: no universe given, no fingerprint
    run = Runner(cfg, [], None, db)
    run.restore(panel, i, universe=list(panel.close.columns))
    assert run.remeasured > 0
    run = Runner(cfg, [], None, db)
    run.restore(panel, i, universe=list(panel.close.columns))
    assert run.remeasured == 0


# ---------- SEC: companies with several tickers ----------

def _client(tmp_path, tickers):
    c = EdgarClient("test test@example.com", str(tmp_path / "e.db"), min_interval=0)
    c._tickers = tickers
    return c


def test_company_filings_match_any_of_its_tickers(tmp_path):
    # SEC lists the common share first, then preferred shares; the old map kept the LAST one
    c = _client(tmp_path, {"111": ["AUB", "AUBAP"], "222": ["UAA", "UA"], "333": ["XYZ"]})
    assert c.cik_to_ticker()["111"] == "AUB"
    assert c.ticker_in("111", {"AUB"}) == "AUB"
    assert c.ticker_in("222", {"UAA"}) == "UAA"
    assert c.ticker_in("222", {"UA"}) == "UA"
    assert c.ticker_in("333", {"AUB"}) == ""
    assert c.ticker_in("333", set()) == "XYZ"


def test_form4_typed_with_another_share_class_is_credited_to_universe_ticker(tmp_path):
    c = _client(tmp_path, {"222": ["UAA", "UA"], "999": ["OWNR"]})
    c.daily_index = lambda d: [
        {"form": "4", "cik": "222", "filename": "f1.txt"},
        {"form": "4", "cik": "999", "filename": "f1.txt"},     # same filing indexed under the reporting owner
        {"form": "4", "cik": "999", "filename": "f2.txt"},
    ]
    c._get = lambda url: types.SimpleNamespace(text=url)
    parsed = {"f1.txt": [{"ticker": "UA", "value": 1.0}], "f2.txt": [{"ticker": "ZZZ", "value": 2.0}]}
    c.parse_form4 = lambda raw: [dict(b) for b in parsed[raw.rsplit("/", 1)[1]]]
    buys = c.form4_buys("2026-11-27", {"UAA"})
    assert [b["ticker"] for b in buys] == ["UAA"]               # f2 is not a universe company: never downloaded


def test_form4_symbol_of_another_company_is_not_remapped(tmp_path):
    c = _client(tmp_path, {"222": ["UAA", "UA"]})
    c.daily_index = lambda d: [{"form": "4", "cik": "222", "filename": "f1.txt"}]
    c._get = lambda url: types.SimpleNamespace(text=url)
    c.parse_form4 = lambda raw: [{"ticker": "OTHER", "value": 1.0}]
    assert c.form4_buys("2026-11-27", {"UAA"}) == []


# ---------- prices: batches of 100, one retry for missing names ----------

def _fake_frame(tickers, idx, blank=()):
    cols = pd.MultiIndex.from_product([["Open", "Close", "Volume"], tickers])
    df = pd.DataFrame(np.ones((len(idx), len(cols))), index=idx, columns=cols)
    for t in blank:
        if t in tickers:
            df.loc[:, (slice(None), t)] = np.nan
    return df


def test_prices_download_in_batches_and_retry_missing_once(monkeypatch, capsys):
    from edgelab.data import prices
    idx = pd.bdate_range("2026-01-05", periods=5)
    calls = []

    def download(tickers, **kw):
        tickers = list(tickers)
        calls.append(tickers)
        if len(calls) == 2:
            raise RuntimeError("throttled")                     # second batch fails outright
        if len(calls) == 1:
            return _fake_frame(tickers, idx, blank=["T003"])    # one name comes back empty
        return _fake_frame(tickers, idx, blank=["T150"])        # retry: T150 still missing

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(download=download))
    names = [f"T{k:03d}" for k in range(250)]
    panel = prices.load_yfinance(names, "2026-01-01")
    assert [len(c) for c in calls[:3]] == [100, 100, 50]
    retried = [t for c in calls[3:] for t in c]
    assert [len(c) for c in calls[3:]] == [100, 1]              # the 101 missing names are retried in batches too
    assert sorted(retried) == sorted(set(retried))              # each one asked for once more, no more
    assert "T003" in retried and "T150" in retried and len(retried) == 101
    got = set(panel.close.columns[panel.close.notna().any()])
    assert "T003" in got and "T150" not in got and len(got) == 249
    assert not panel.close.columns.duplicated().any()
    assert "missing after one retry: T150" in capsys.readouterr().out
