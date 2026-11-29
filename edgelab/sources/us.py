"""United States: SEC EDGAR (Form 4 insider buys, 8-K earnings, Form 10 spin-offs)."""
import dataclasses

import pandas as pd

from .. import markets
from ..data.edgar import EdgarClient, IndexNotReady
from .base import Source, SourceError


MAX_PENDING_DAYS = 7


class EdgarSource(Source):
    name = "edgar"

    def __init__(self, cfg, scfg, db_path, http=None, client=None):
        super().__init__(cfg, scfg, db_path, http)
        self.user_agent = cfg["sec"]["user_agent"]
        self.client = client or EdgarClient(self.user_agent, db_path)
        self.min_history = cfg.get("signals", {}).get("insider_cluster", {}).get("min_history_days", 365)

    def _check_contact(self):
        if "example.com" in self.user_agent:
            raise SourceError("edit sec.user_agent in config.yaml: SEC requires a real contact e-mail")

    def extra_tickers(self, date) -> set:
        try:
            self._check_contact()
            return self.client.spinoff_watch(date)
        except Exception:
            return set()

    def fetch(self, date, universe, panel=None, llm=None):
        """Filings from the SEC daily index of `date`. If that index is not published yet, the day is remembered
        and read on the next run, with its events dated that later session (when EdgeLab first saw them), so
        nothing is ever backdated. Pending days older than MAX_PENDING_DAYS are dropped."""
        self._check_contact()
        us = {t for t in universe if markets.suffix(t) == ""}
        if not us:
            return []
        day = pd.Timestamp(date).normalize()
        events = []
        for pending in self._pending():
            if (day - pending).days > MAX_PENDING_DAYS:
                self._clear(pending)
                continue
            if pending >= day:
                continue
            try:
                got = self._read(pending, us, panel)
            except IndexNotReady:
                continue
            events += [dataclasses.replace(e, date=day) if e.date < day else e for e in got]
            self._clear(pending)
        try:
            events += self._read(day, us, panel)
        except IndexNotReady:
            self._check_not_refused(day)
            self.mark(f"pending:{day:%Y-%m-%d}")
            print(f"  edgar: the SEC index for {day.date()} is not published yet; it will be read on the next run")
        return events

    def _read(self, day, us, panel) -> list:
        ev = self.client.insider_events(day, us, min_history_days=self.min_history)
        ev += self.client.earnings_events(day, us)
        ev += self.client.spinoff_events(day, panel)
        return ev

    def _check_not_refused(self, day):
        """A 403 for today's index normally means 'not built yet'. If the two business days before it are refused
        as well, the SEC is rejecting EdgeLab (e.g. its User-Agent): report that instead of waiting silently."""
        for back in (1, 2):
            try:
                self.client.daily_index(day - pd.offsets.BDay(back))
                return
            except IndexNotReady:
                continue
        raise SourceError("the SEC refused the last three daily indexes: check sec.user_agent in config.yaml")

    def _pending(self) -> list:
        rows = self.db.execute("SELECT key FROM source_seen WHERE source=? AND key LIKE 'pending:%'", (self.name,))
        return sorted(pd.Timestamp(k[len("pending:"):]) for (k,) in rows.fetchall())

    def _clear(self, day):
        self.db.execute("DELETE FROM source_seen WHERE source=? AND key=?", (self.name, f"pending:{day:%Y-%m-%d}"))
        self.db.commit()
