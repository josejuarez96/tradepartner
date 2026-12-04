"""Bounded, read-only store access for event studies."""

from __future__ import annotations

from datetime import UTC, date, datetime

import polars as pl

from tradepartner.calendar import is_session, previous_session, session_close
from tradepartner.config import Settings
from tradepartner.store.asof import (
    adjusted_prices_as_of,
    facts_as_of,
    packaged_dividend_reviews,
    prices_as_of,
)
from tradepartner.store.benchmarks import (
    BenchmarkIdentityError,
    research_benchmark_security_ids,
)
from tradepartner.store.db import open_read_only
from tradepartner.universe import (
    _NEW_YORK,
    _split_factors,
    already_split_divisor,
    straddle_terms,
)


class EventStudyReader:
    """Read market data only at the registered window's closing instant or earlier."""

    def __init__(self, settings: Settings, window_end: date) -> None:
        self.settings = settings
        closing_session = window_end if is_session(window_end) else previous_session(window_end)
        self.cutoff = session_close(closing_session)
        self.max_read_t: datetime | None = None

    def _record(self, t: datetime) -> datetime:
        if t.tzinfo is None or t.utcoffset() is None:
            raise ValueError("known_at must be timezone-aware UTC")
        t = t.astimezone(UTC)
        if t > self.cutoff:
            raise ValueError("read after window end")
        if self.max_read_t is None or t > self.max_read_t:
            self.max_read_t = t
        return t

    def benchmark(self, symbol: str, *, start: date) -> str:
        """Resolve a benchmark identity by symbol (#840), refusing ticker reuse.

        Identity rows are snapshot-static, stamped after any historical window, so
        they are read by symbol and not gated on `known_at`; bars stay cut at the
        window end in `bars`.
        """
        self._record(self.cutoff)
        if start > self.cutoff.date():
            raise ValueError(f"benchmark {symbol!r} starts after the window end")
        with open_read_only(self.settings) as conn:
            try:
                ids = research_benchmark_security_ids(
                    conn, [symbol], start=start, through=self.cutoff.date()
                )
            except BenchmarkIdentityError as exc:
                raise ValueError(f"benchmark {symbol!r} is missing or ambiguous: {exc}") from exc
        return next(iter(ids.values()))

    def bars(
        self, security_ids: list[str], *, sessions_from: date
    ) -> tuple[pl.DataFrame, pl.DataFrame]:
        """Return dividend-adjusted and raw traded bars at the window-end cut.

        The dividends are gated on the packaged reviewed list (#3015): a duplicate
        not yet repaired applies once, and an unexplained equal-amount group is left
        unapplied, never summed twice."""
        t = self._record(self.cutoff)
        with open_read_only(self.settings) as conn:
            adjusted = adjusted_prices_as_of(
                conn,
                t,
                security_ids,
                include_dividends=True,
                settings=self.settings,
                traded_only=True,
                sessions_from=sessions_from,
                dividend_reviews=packaged_dividend_reviews(),
            )
            raw = prices_as_of(
                conn,
                t,
                security_ids,
                traded_only=True,
                sessions_from=sessions_from,
            )
        return adjusted, raw

    def split_factor(
        self,
        security_id: str,
        event_known_at: datetime,
        *,
        as_of: date,
        through: date,
        facts_read: str = "event_known_at",
        history: list[tuple[date, float, datetime]] | None = None,
    ) -> float:
        """Product of the split ratios known at the read time with `as_of < ex_date <= through`.

        Universe rule 8 (#3055): a share count dated `as_of` is carried to the price
        date `through` by the splits in between, via `universe._split_factors` (the
        live revision per action, a cancelled split not at all). Only splits known at
        the event or declared window cut (`facts_read`, as `shares`) count, so a split
        announced later never moves the count (#3681).

        With `universe.shares_split_dating` on (#3701) and `history` given (one
        `(as_of, value, known_at)` per date, ascending, the last being the fact), the
        walk of `universe.shares_as_of` (#3055) runs over it: each fact filed after a
        split dated after its `as_of` that already reports the post-split count is
        read back as filed, and the next fact's baseline is that split-dated value. The
        first fact stays as filed. Outlier and pre-trading-seed filters are not applied.
        Splits are those known at the read time."""
        if facts_read not in {"event_known_at", "window_end"}:
            raise ValueError("invalid facts_read mode")
        event_t = self._record(event_known_at)
        t = self._record(self.cutoff if facts_read == "window_end" else event_t)
        dating = self.settings.universe.shares_split_dating and bool(history)
        accepted = [h[2].astimezone(_NEW_YORK).date() for h in history or []]
        with open_read_only(self.settings) as conn:
            splits = _split_factors(
                conn, t, [security_id], max([through, *accepted]) if dating else through
            )
        listed = splits.get(security_id, [])
        factor = 1.0
        for ex_date, ratio in listed:
            if as_of < ex_date <= through:
                factor *= ratio
        if dating and history:
            baseline = (history[0][0], history[0][1])
            divisor = 1.0
            for (day, value, _), accepted_day in zip(history[1:], accepted[1:], strict=True):
                straddling, moved = straddle_terms(listed, baseline, day, accepted_day)
                divisor = already_split_divisor(value, moved, straddling)
                baseline = (day, value / divisor)
            factor /= divisor
        return factor

    def shares(
        self,
        security_id: str,
        event_known_at: datetime,
        *,
        fact_name: str,
        facts_read: str = "event_known_at",
    ) -> list[dict[str, object]]:
        """Return company-level shares known at the event or declared window cut."""
        if facts_read not in {"event_known_at", "window_end"}:
            raise ValueError("invalid facts_read mode")
        event_t = self._record(event_known_at)
        t = self._record(self.cutoff if facts_read == "window_end" else event_t)
        with open_read_only(self.settings) as conn:
            frame = facts_as_of(conn, t, [security_id])
        return (
            frame.filter((pl.col("fact_name") == fact_name) & (pl.col("class_member") == ""))
            .sort(["as_of_date", "known_at"])
            .to_dicts()
        )
