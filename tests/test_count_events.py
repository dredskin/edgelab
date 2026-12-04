"""`edgelab count-events`: counts only, the same rules as the live signals, nothing written."""
import sqlite3

import numpy as np
import pandas as pd

from edgelab import count_events as ce
from edgelab.data.prices import PricePanel
from edgelab.signals.base import Pick, Signal


def test_joint_filers_are_one_buyer_and_clusters_need_different_people():
    rows = [
        # LRN 2026-12-02: one director and his fund's GP and LP, same shares: ONE buyer, no cluster
        ("Haggart Dylan G.", "LRN", "2026-11-02", 1000.0, 50.0),
        ("Fivespan Partners GP, LLC", "LRN", "2026-11-02", 1000.0, 50.0),
        ("Fivespan Partners, LP", "LRN", "2026-11-02", 1000.0, 50.0),
        # two different insiders the same day: a cluster
        ("Ann", "ABC", "2026-11-03", 10.0, 5.0),
        ("Bob", "ABC", "2026-11-03", 20.0, 5.1),
        # Ann again later: not first-time any more
        ("Ann", "ABC", "2026-11-20", 30.0, 5.2),
    ]
    t = ce.insider_counts(rows, "2026-11-01", "2026-11-30", min_cluster=2)
    m = t.loc["2026-11"]
    assert m["purchase_days"] == 3
    assert m["cluster_days"] == 1                      # ABC on 11-03 only; LRN's three names are one person
    assert m["first_time_days"] == 2                   # LRN 11-02, ABC 11-03; not Ann's repeat on 11-20
    assert m["would_fire"] == 2


def test_a_buyer_seen_before_the_window_is_not_first_time():
    rows = [("Ann", "ABC", "2026-09-15", 1.0, 1.0), ("Ann", "ABC", "2026-11-03", 2.0, 1.0)]
    t = ce.insider_counts(rows, "2026-11-01", "2026-11-30")
    assert t.loc["2026-11", "first_time_days"] == 0 and "2026-09" not in t.index


class SeesOnlyThePast(Signal):
    """Fires once per session and checks it was never shown a later price."""
    name = "probe"

    def generate(self, ctx):
        assert ctx.prices.dates[-1] == ctx.asof
        return [Pick(self.name, "A", +1, 1.0, 5)]


def test_replay_runs_each_session_with_prices_up_to_that_day_only():
    idx = pd.bdate_range("2026-09-01", "2026-11-30")
    f = pd.DataFrame({"A": np.linspace(10, 12, len(idx))}, index=idx)
    t = ce.replay_counts(PricePanel(f, f, f), [SeesOnlyThePast({})], "2026-10-01", "2026-11-30")
    assert t.loc["2026-10", "probe"] == len(pd.bdate_range("2026-10-01", "2026-10-31"))
    assert "2026-09" not in t.index


def test_nothing_is_written_to_the_database(tmp_path):
    path = tmp_path / "edgelab.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE insider_history(owner TEXT, ticker TEXT, date TEXT, shares REAL, price REAL)")
    db.execute("CREATE TABLE picks(signal TEXT, ticker TEXT, asof TEXT)")
    db.execute("INSERT INTO picks VALUES('earnings_drift','CBRL','2026-12-02')")
    db.commit()
    db.close()
    before = path.read_bytes()
    (tmp_path / "cache").mkdir()
    for i in range(6):
        (tmp_path / "cache" / f"{i}.json").write_text("{}")
    assert ce.earnings_pass_rate(path, tmp_path / "cache") == (1, 6)
    assert ce.insider_rows(path, {"ABC"}) == []
    assert ce.live_counts(path, "gov_contract") == (0, None)
    assert path.read_bytes() == before                  # opened read-only


def test_summary_adds_the_holding_period_and_respects_min_weeks():
    cfg = {"tournament": {"min_trades": 40, "lab_min_trades": 80, "min_weeks": 8},
           "signals": {"insider_cluster": {"horizon": 21}}, "lab": {"cascade_rebound": {"horizon": 5}}}
    months = [f"2026-{m:02d}" for m in range(1, 13)]
    table = pd.DataFrame({"insider_would_fire": [100] * 12, "cascade_rebound": [10] * 12,
                          "tax_loss_rebound": [85] + [0] * 11}, index=months)
    s = ce.summarize(table, cfg, (0, 0), {}).set_index("signal")
    # 100 a month would reach 40 in under two weeks, but a review needs 8 weeks of entries, then one 21-day hold
    assert s.loc["insider_cluster", "months_to_review"] == f"{8 / 4.345 + 1.0:.1f}"
    assert s.loc["cascade_rebound", "months_to_review"] == f"{80 / 10 + 5 / 21:.1f}"
    # 85 picks every December are enough trades, but only ONE entry week a year: 8 weeks take 8 years
    assert s.loc["tax_loss_rebound", "months_to_review"] == "96.0"
    assert s.loc["buyback", "months_to_review"] == "never"
