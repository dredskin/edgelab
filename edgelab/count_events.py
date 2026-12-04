"""`edgelab count-events`: how often each signal would fire, month by month, over the past year.

Counts only. No returns are computed, nothing is written to the database or the tournament, and the LLM is never
run on old text (CLAUDE.md rule 2): earnings_drift is estimated from the number of earnings releases times the
share of live readings that cleared the threshold so far. The point is to replace guesses about "trades per month"
with real counts, and so estimate when each signal can first be reviewed (min_trades, lab_min_trades).

What each count is, and how far it can be trusted:
  insider_cluster   from insider_history (the SEC backfill). Joint filers (one person and the funds he controls,
                    same shares on the same day) are merged into one buyer. "cluster" days are exact. "first-time"
                    days are an UPPER bound: history only starts with the backfill, so early in the year more buyers
                    look new than really are. The live signal only uses first-time once a stock has 365 days of
                    history, so in the past year it would have fired on clusters alone.
  cascade_rebound,  the real signal code, replayed on each past session with prices up to that day only.
  tax_loss_rebound
  earnings_drift    8-K filings with Item 2.02 (results) per month, from SEC's per-company filing lists; estimated
                    picks = releases x the live pass rate so far (small sample, shown with it).
  spinoff_orphan    new Form 10-12B registrations (any company) per month: an upper bound, since a pick also
                    needs the shares to list and then fall.
  gov_contract      no history (the Pentagon feed only shows its latest pages): live events recorded so far.
Signals whose sources are switched off (international, buyback, large_stake, supply_chain, herding_fade) cannot fire.
"""
import sqlite3
from collections import defaultdict

import numpy as np
import pandas as pd

from .data.events import EventStore
from .signals.base import Context

SUBMISSIONS = "https://data.sec.gov/submissions/CIK{:010d}.json"


def _read_only(db_path):
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


def month(d) -> str:
    return pd.Timestamp(d).strftime("%Y-%m")


# ---------- insider_cluster ----------
def insider_counts(rows, start, end, min_cluster=2) -> pd.DataFrame:
    """rows: (owner, ticker, date 'YYYY-MM-DD', shares, price) from insider_history. Per month: stock-days with a
    purchase, cluster days (>= min_cluster different buyers) and first-time days (a buyer with no earlier purchase of
    that stock in the recorded history; an upper bound)."""
    # Joint filers report the same shares on the same day under each name: one buyer. Union names that co-occur.
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    groups = defaultdict(set)
    for owner, tk, d, sh, px in rows:
        groups[(tk, d, sh, px)].add(owner)
    for (tk, *_), owners in groups.items():
        owners = sorted(owners)
        for o in owners[1:]:
            parent[find((tk, o))] = find((tk, owners[0]))
    first_seen = {}                                   # (ticker, buyer) -> first date bought
    by_day = defaultdict(set)                         # (ticker, date) -> buyers
    for owner, tk, d, *_ in sorted(rows, key=lambda r: r[2]):
        b = find((tk, owner))
        first_seen.setdefault(b, d)
        by_day[(tk, d)].add(b)
    out = defaultdict(lambda: {"purchase_days": 0, "cluster_days": 0, "first_time_days": 0, "would_fire": 0})
    s, e = pd.Timestamp(start).strftime("%Y-%m-%d"), pd.Timestamp(end).strftime("%Y-%m-%d")
    for (tk, d), buyers in by_day.items():
        if not (s <= d <= e):
            continue
        m = out[month(d)]
        cluster = len(buyers) >= min_cluster
        first = any(first_seen[b] == d for b in buyers)
        m["purchase_days"] += 1
        m["cluster_days"] += cluster
        m["first_time_days"] += first
        m["would_fire"] += cluster or first
    return pd.DataFrame.from_dict(out, orient="index").sort_index()


# ---------- price-only signals ----------
def replay_counts(panel, signals, start, end) -> pd.DataFrame:
    """Run each price-only signal on every session in [start, end], with prices up to that session only."""
    out = defaultdict(lambda: defaultdict(int))
    empty = EventStore()
    for d in panel.dates[(panel.dates >= pd.Timestamp(start)) & (panel.dates <= pd.Timestamp(end))]:
        ctx = Context(d, panel.upto(d), empty, None)
        for s in signals:
            out[month(d)][s.name] += len(s.generate(ctx))
    df = pd.DataFrame.from_dict({m: dict(v) for m, v in out.items()}, orient="index").sort_index()
    for s in signals:
        if s.name not in df:
            df[s.name] = 0
    return df.fillna(0).astype(int)


# ---------- SEC: earnings releases and spin-off registrations ----------
def earnings_counts(client, universe, start, end, log=print) -> pd.DataFrame:
    """8-K filings with Item 2.02 per month, for universe companies, from each company's SEC filing list."""
    ciks = {}
    for cik, tks in client.tickers_by_cik().items():
        tk = next((t for t in tks if t in universe), None)
        if tk:
            ciks[int(cik)] = tk
    out, failed = defaultdict(int), 0
    s, e = pd.Timestamp(start).strftime("%Y-%m-%d"), pd.Timestamp(end).strftime("%Y-%m-%d")
    for i, cik in enumerate(sorted(ciks), 1):
        try:
            recent = client._get(SUBMISSIONS.format(cik)).json()["filings"]["recent"]
        except Exception:
            failed += 1
            continue
        for form, d, items in zip(recent.get("form", []), recent.get("filingDate", []), recent.get("items", [])):
            if form == "8-K" and "2.02" in (items or "") and s <= d <= e:
                out[month(d)] += 1
        if i % 100 == 0:
            log(f"  earnings: {i} of {len(ciks)} companies read")
    if failed:
        log(f"  ! earnings: {failed} of {len(ciks)} companies could not be read (counts are a little low)")
    return pd.DataFrame({"earnings_releases": pd.Series(out, dtype=int)}).sort_index()


def spinoff_counts(client, start, end, log=print) -> pd.DataFrame:
    """New Form 10-12B registrations (first filing per company) per month, from the daily EDGAR indexes."""
    seen, out, skipped = set(), defaultdict(int), 0
    days = pd.bdate_range(start, end)
    for i, d in enumerate(days, 1):
        try:
            rows = client.daily_index(d)
        except Exception:
            skipped += 1
            continue
        for r in rows:
            if r["form"].startswith("10-12B") and r["cik"] not in seen:
                seen.add(r["cik"])
                out[month(d)] += 1
        client._index.pop(pd.Timestamp(d).normalize(), None)     # keep memory flat
        if i % 50 == 0:
            log(f"  spin-offs: {i} of {len(days)} days read")
    if skipped:
        log(f"  spin-offs: {skipped} day(s) without an index (holidays or not reachable)")
    return pd.DataFrame({"spinoff_registrations": pd.Series(out, dtype=int)}).sort_index()


# ---------- live facts from the database (read-only) ----------
def earnings_pass_rate(db_path, cache_dir) -> tuple:
    """(earnings_drift picks, documents the LLM has scored): the share of live readings that cleared the bar. Every
    scored document leaves one answer in the LLM cache, so the cache size is the honest denominator."""
    from pathlib import Path
    docs = len(list(Path(cache_dir).glob("*.json"))) if Path(cache_dir).is_dir() else 0
    db = _read_only(db_path)
    try:
        picks = db.execute("SELECT COUNT(*) FROM picks WHERE signal='earnings_drift'").fetchone()[0]
    except sqlite3.Error:
        picks = 0
    finally:
        db.close()
    return picks, max(docs, picks)


def live_counts(db_path, signal) -> tuple:
    """(picks so far, first asof) for a signal, from the tournament's own record."""
    db = _read_only(db_path)
    try:
        n, first = db.execute("SELECT COUNT(*), MIN(asof) FROM picks WHERE signal=?", (signal,)).fetchone()
    except sqlite3.Error:
        return 0, None
    finally:
        db.close()
    return n, first


def insider_rows(db_path, universe) -> list:
    db = _read_only(db_path)
    try:
        rows = db.execute("SELECT owner, ticker, date, shares, price FROM insider_history").fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        db.close()
    return [r for r in rows if r[1] in universe]


# ---------- summary ----------
def summarize(table: pd.DataFrame, cfg: dict, pass_rate: tuple, live: dict) -> pd.DataFrame:
    """One row per signal: per-month rate (12 months and last 3), the trades needed for a first review, and the
    estimated months until that review. A review counts SETTLED trades spread over min_weeks entry weeks, so the
    estimate is max(trades needed / rate, min_weeks) plus one holding period."""
    t = cfg["tournament"]
    need_core, need_lab = int(t["min_trades"]), int(t["lab_min_trades"])
    min_months = float(t.get("min_weeks", 8)) / 4.345
    horizons = {k: v.get("horizon", 20) for block in ("signals", "lab") for k, v in (cfg.get(block) or {}).items()
                if isinstance(v, dict)}
    rows = []

    def add(name, kind, series, note):
        series = series if series is not None else pd.Series(dtype=float)
        per12 = float(series.sum()) / max(len(table), 1)
        per3 = float(series.tail(3).mean()) if len(series) else 0.0
        need = need_lab if kind == "lab" else need_core
        hold = horizons.get(name, 20) / 21.0                       # trading days -> months
        if name == "tax_loss_rebound":
            # Fires on one session a year, so every year adds ONE entry week: the min_weeks spread alone takes
            # min_weeks years, however many stocks it picks each December.
            years = max(need / (per12 * 12), float(t.get("min_weeks", 8))) if per12 > 0 else float("inf")
            months = years * 12
        else:
            months = max(need / per3, min_months) + hold if per3 > 0 else float("inf")
        rows.append(dict(signal=name, type=kind, per_month_12m=round(per12, 1), per_month_last3=round(per3, 1),
                         needed=need, months_to_review=(f"{months:.1f}" if np.isfinite(months) else "not at this rate"),
                         note=note))

    if "insider_would_fire" in table:
        add("insider_cluster", "core", table["insider_would_fire"],
            "clusters exact; first-time buys an upper bound (short history)")
    if "earnings_drift_est" in table:
        k, n = pass_rate
        add("earnings_drift", "core", table["earnings_drift_est"],
            f"releases x live pass rate {k}/{n}" + (" (tiny sample)" if n < 30 else ""))
    if "spinoff_registrations" in table:
        add("spinoff_orphan", "core", table["spinoff_registrations"], "registrations: upper bound")
    for name in ("cascade_rebound", "tax_loss_rebound"):
        if name in table:
            add(name, "lab", table[name], "one entry week a year: the 8-week spread rule takes 8 Decembers"
                if name == "tax_loss_rebound" else "real signal code replayed")
    n, first = live.get("gov_contract", (0, None))
    rows.append(dict(signal="gov_contract", type="lab", per_month_12m=None, per_month_last3=None, needed=need_lab,
                     months_to_review="unknown", note=f"no history; {n} live pick(s) since {first or 'start'}"))
    for name in ("earnings_drift_intl", "insider_intl", "buyback", "large_stake", "supply_chain", "herding_fade"):
        rows.append(dict(signal=name, type="lab", per_month_12m=0.0, per_month_last3=0.0, needed=need_lab,
                         months_to_review="never", note="cannot fire: its source is switched off"))
    return pd.DataFrame(rows)
