"""External selections enter only when known and through the ordinary engine plan."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import duckdb
import polars as pl
import pytest

from backtest.fake_provider import FakeProvider
from backtest.test_engine_exits import (
    LEVEL,
    SESSIONS,
    T0,
    T1,
    _assert_exit,
)
from backtest.test_engine_exits import (
    _provider as exit_provider,
)
from tradepartner.backtest import hypothesis
from tradepartner.backtest.engine import plan, run
from tradepartner.backtest.store_provider import resolve_tickers_as_of
from tradepartner.calendar import session_close
from tradepartner.config import Settings
from tradepartner.store import delistings, registry, schema
from tradepartner.store.db import configure_connection, insert_row

DAY = date(2024, 1, 31)
SETTINGS = Settings(_env_file=None)
NEXT = date(2024, 2, 29)


def _provider() -> FakeProvider:
    provider = FakeProvider(
        prices=pl.DataFrame(), members={DAY: ["A", "B"], NEXT: ["A", "B"]}, benchmarks={}
    )
    provider.external_listings = pl.DataFrame(
        [
            ("A", "OLD", date(2020, 1, 1), session_close(date(2020, 1, 2))),
            ("A", "NEW", date(2024, 2, 1), session_close(date(2024, 2, 1))),
        ],
        schema={
            "security_id": pl.Utf8,
            "ticker": pl.Utf8,
            "valid_from": pl.Date,
            "known_at": pl.Datetime("us", "UTC"),
        },
        orient="row",
    )
    return provider


def _params(path: Path, **extra: object) -> Settings:
    count = pl.read_csv(path).height if path.suffix == ".csv" else pl.read_parquet(path).height
    return Settings(
        _env_file=None,
        external={
            "path": str(path),
            "sha256": sha256(path.read_bytes()).hexdigest(),
            "row_count": count,
        },
        **extra,
    )


def test_known_at_universe_and_weight_cap(tmp_path: Path) -> None:
    path = tmp_path / "selections.csv"
    pl.DataFrame(
        [
            (session_close(DAY), "A", "long", 0.8),
            (session_close(DAY), "B", "long", 0.8),
            (session_close(DAY), "OUT", "long", 0.2),
            (session_close(DAY).replace(hour=23), "LATE", "long", 0.2),
        ],
        schema={
            "known_at": pl.Datetime("us", "UTC"),
            "security_id": pl.Utf8,
            "side": pl.Utf8,
            "weight": pl.Float64,
        },
        orient="row",
    ).write_csv(path)
    result = plan(_provider(), _params(path), DAY, family="external")
    assert result.targets == {"A": 0.5, "B": 0.5}
    assert result.exclusions["not_in_universe"] == ("OUT",)
    assert "LATE" not in result.targets


def test_ticker_resolves_at_selection_date(tmp_path: Path) -> None:
    path = tmp_path / "selections.parquet"
    pl.DataFrame(
        [
            (datetime(2024, 1, 30, tzinfo=UTC), "OLD", "long", 0.4),
            (datetime(2024, 2, 2, tzinfo=UTC), "NEW", "long", 0.6),
            (datetime(2024, 1, 30, tzinfo=UTC), "UNKNOWN", "long", 0.3),
        ],
        schema={
            "known_at": pl.Datetime("us", "UTC"),
            "ticker": pl.Utf8,
            "side": pl.Utf8,
            "weight": pl.Float64,
        },
        orient="row",
    ).write_parquet(path)
    provider = _provider()
    first = plan(provider, _params(path), DAY, family="external")
    second = plan(provider, _params(path), NEXT, family="external")
    assert first.targets == {"A": 0.4}
    assert first.counts["n_unresolved_tickers"] == 1
    assert second.targets == {"A": 0.6}


def test_changed_file_is_refused_even_after_it_was_cached(tmp_path: Path) -> None:
    path = tmp_path / "selection.csv"
    path.write_text("known_at,security_id,side,weight\n2024-01-30T20:00:00Z,A,long,0.4\n")
    params = _params(path)
    assert plan(_provider(), params, DAY, family="external").targets == {"A": 0.4}
    path.write_text("known_at,security_id,side,weight\n2024-01-30T20:00:00Z,A,long,0.5\n")
    with pytest.raises(ValueError, match="file changed"):
        plan(_provider(), params, DAY, family="external")


def test_score_input_uses_existing_rank_construction(tmp_path: Path) -> None:
    path = tmp_path / "scores.csv"
    path.write_text(
        "known_at,security_id,side,score\n"
        "2024-01-30T20:00:00Z,A,long,2\n"
        "2024-01-30T20:00:00Z,B,long,1\n"
    )
    params = _params(path)
    params = params.model_copy(
        update={"external": params.external.model_copy(update={"top_fraction": 0.5})}
    )
    assert plan(_provider(), params, DAY, family="external").targets == {"A": 1.0}


def test_store_ticker_readers_resolve_rename_as_of_date() -> None:
    with duckdb.connect(":memory:") as conn:
        schema.init_schema(conn)
        known = datetime(2024, 1, 1, tzinfo=UTC)
        for ticker, valid_from in (("OLD", date(2020, 1, 1)), ("NEW", date(2024, 2, 1))):
            insert_row(
                conn,
                "listings",
                {
                    "security_id": "A",
                    "ticker": ticker,
                    "exchange": "NYSE",
                    "class_title": None,
                    "valid_from": valid_from,
                    "known_at": known,
                    "ingested_at": known,
                    "source": "fixture",
                    "provenance": "snapshot",
                },
            )
        insert_row(
            conn,
            "symbol_changes",
            {
                "security_id": "A",
                "old_symbol": "OLD",
                "new_symbol": "NEW",
                "old_cusip": "",
                "new_cusip": "",
                "process_date": date(2024, 2, 1),
                "source_action_id": "rename",
                "known_at": known,
                "ingested_at": known,
                "source": "fixture",
                "provenance": "action",
            },
        )

        assert resolve_tickers_as_of(conn, session_close(DAY), ["OLD", "NEW"], SETTINGS) == {
            "OLD": "A"
        }
        assert resolve_tickers_as_of(conn, session_close(NEXT), ["OLD", "NEW"], SETTINGS) == {
            "NEW": "A"
        }
        # 2024-02-01 01:00 UTC is still 2024-01-31 in New York: the rename is not yet in
        # force, so the old ticker still resolves (no look-ahead through the UTC date).
        evening = datetime(2024, 2, 1, 1, 0, tzinfo=UTC)
        assert resolve_tickers_as_of(conn, evening, ["OLD", "NEW"], SETTINGS) == {"OLD": "A"}
        # A second security bearing the same ticker makes it ambiguous: unresolved.
        insert_row(
            conn,
            "listings",
            {
                "security_id": "B",
                "ticker": "NEW",
                "exchange": "NYSE",
                "class_title": None,
                "valid_from": date(2024, 2, 1),
                "known_at": known,
                "ingested_at": known,
                "source": "fixture",
                "provenance": "snapshot",
            },
        )
        assert resolve_tickers_as_of(conn, session_close(NEXT), ["NEW"], SETTINGS) == {}
        # A fact known only after the stamp is not used.
        late = datetime(2024, 3, 5, tzinfo=UTC)
        insert_row(
            conn,
            "listings",
            {
                "security_id": "C",
                "ticker": "LATER",
                "exchange": "NYSE",
                "class_title": None,
                "valid_from": date(2024, 1, 2),
                "known_at": late,
                "ingested_at": late,
                "source": "fixture",
                "provenance": "snapshot",
            },
        )
        assert resolve_tickers_as_of(conn, session_close(NEXT), ["LATER"], SETTINGS) == {}
        assert resolve_tickers_as_of(conn, late, ["LATER"], SETTINGS) == {"LATER": "C"}


def test_delisted_selection_uses_engine_exit_value(tmp_path: Path) -> None:
    """TEST-ONLY HARNESS: a synthetic trial and fixture store exercise the real engine."""
    path = tmp_path / "selection.csv"
    pl.DataFrame(
        [(session_close(T0), "X", "long", 1.0)],
        schema={
            "known_at": pl.Datetime("us", "UTC"),
            "security_id": pl.Utf8,
            "side": pl.Utf8,
            "weight": pl.Float64,
        },
        orient="row",
    ).write_csv(path)
    params = _params(
        path,
        costs={"per_side_bps": LEVEL},
        holdout={"start": date(2025, 1, 1), "end": date(2025, 12, 31)},
        backtest={"stale_exit_sessions": 10000},
    )
    # The fixture registry is in-memory; no real store or holdout is read.
    with duckdb.connect(":memory:") as conn:
        schema.init_schema(conn)
        frozen = hypothesis.frozen_params_of(params, family="external")
        record = registry.register_hypothesis(
            conn,
            slug="external-fixture",
            family="external",
            title="fixture",
            doc_path="fixture",
            doc_sha256="0" * 64,
            params=frozen,
            in_sample_start=date(2020, 1, 1),
            holdout_start=date(2025, 1, 1),
            holdout_end=date(2025, 12, 31),
            registered_by="test",
            settings=params,
        )
        handle = registry.open_trial(
            conn,
            hypothesis_id=record.hypothesis_id,
            kind="in_sample",
            start_session=T0,
            end_session=T1,
            data_cutoff=None,
            synthetic=True,
            run_by="test",
            settings=params,
        )
        end = date(2024, 2, 15)
        skip = [("X", s) for s in SESSIONS if s > end]
        listing = [("X", date(2010, 1, 4), delistings.DELISTED, end, date(2024, 2, 20))]
        provider = exit_provider(skip=skip, x_until=T0, listing_rows=listing)
        result = run(params, provider, T0, T1, handle, [LEVEL], family="external")[LEVEL]
        twin_handle = registry.open_trial(
            conn,
            hypothesis_id=record.hypothesis_id,
            kind="in_sample",
            start_session=T0,
            end_session=T1,
            data_cutoff=None,
            synthetic=True,
            run_by="test",
            settings=params,
        )
        twin = run(
            params,
            exit_provider(skip=skip, x_until=T0),
            T0,
            T1,
            twin_handle,
            [LEVEL],
            family="external",
        )[LEVEL]
    assert result.rebalances[0].n_delisting_exits == 1
    assert result.delisting_exits[0].security_id == "X"
    assert result.delisting_exits[0].end_session == end
    assert _assert_exit(result, twin, "X", end, T1) > 0


def _write(path: Path, rows: list[tuple[datetime, str, str, float]], value: str = "weight") -> Path:
    pl.DataFrame(
        rows,
        schema={
            "known_at": pl.Datetime("us", "UTC"),
            "security_id": pl.Utf8,
            "side": pl.Utf8,
            value: pl.Float64,
        },
        orient="row",
    ).write_csv(path)
    return path


def test_a_later_list_replaces_the_earlier_one(tmp_path: Path) -> None:
    """Each known_at is a whole list: a name the next list omits leaves the book."""
    path = _write(
        tmp_path / "lists.csv",
        [
            (datetime(2024, 1, 30, tzinfo=UTC), "A", "long", 0.5),
            (datetime(2024, 1, 30, tzinfo=UTC), "B", "long", 0.5),
            (datetime(2024, 2, 20, tzinfo=UTC), "B", "long", 0.7),
        ],
    )
    provider = _provider()
    assert plan(provider, _params(path), DAY, family="external").targets == {"A": 0.5, "B": 0.5}
    assert plan(provider, _params(path), NEXT, family="external").targets == {"B": 0.7}


def test_a_row_known_one_microsecond_after_the_read_is_not_used(tmp_path: Path) -> None:
    t = session_close(DAY)
    path = _write(
        tmp_path / "edge.csv",
        [(t, "A", "long", 0.4), (t + timedelta(microseconds=1), "B", "long", 0.9)],
    )
    assert plan(_provider(), _params(path), DAY, family="external").targets == {"A": 0.4}


def test_no_list_known_yet_is_an_empty_book(tmp_path: Path) -> None:
    path = _write(tmp_path / "future.csv", [(datetime(2024, 2, 20, tzinfo=UTC), "A", "long", 1.0)])
    assert plan(_provider(), _params(path), DAY, family="external").targets == {}


def test_a_name_twice_in_one_list_is_refused(tmp_path: Path) -> None:
    stamp = datetime(2024, 1, 30, tzinfo=UTC)
    path = _write(tmp_path / "dup.csv", [(stamp, "A", "long", 0.4), (stamp, "A", "long", 0.2)])
    with pytest.raises(ValueError, match="twice"):
        plan(_provider(), _params(path), DAY, family="external")


def test_score_files_and_short_rows_are_refused_where_they_would_mislead(tmp_path: Path) -> None:
    stamp = datetime(2024, 1, 30, tzinfo=UTC)
    scores = _write(tmp_path / "s.csv", [(stamp, "A", "long", 2.0)], value="score")
    signed = {"side": "long_short", "gross_exposure": 1.0, "net_exposure": 0.0}
    with pytest.raises(ValueError, match="needs weights"):
        plan(_provider(), _params(scores, portfolio=signed), DAY, family="external")
    short = _write(tmp_path / "short.csv", [(stamp, "A", "short", 0.5)])
    with pytest.raises(ValueError, match="long_short"):
        plan(_provider(), _params(short), DAY, family="external")


def test_placebo_over_explicit_weights_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path / "w.csv", [(datetime(2024, 1, 30, tzinfo=UTC), "A", "long", 0.4)])
    params = _params(path, strategy={"placebo": "shuffle"})
    with pytest.raises(ValueError, match="placebo"):
        plan(_provider(), params, DAY, family="external")


def test_an_unfrozen_file_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path / "w.csv", [(datetime(2024, 1, 30, tzinfo=UTC), "A", "long", 0.4)])
    params = Settings(_env_file=None, external={"path": str(path)})
    with pytest.raises(ValueError, match="frozen"):
        plan(_provider(), params, DAY, family="external")


def _fact(**row: object) -> dict[str, object]:
    known = row.pop("known_at")
    return {**row, "known_at": known, "ingested_at": known}


def test_a_ticker_reused_after_a_delisting_resolves_to_the_new_holder() -> None:
    """The dead holder no longer bears the ticker once its listing ended; until the new
    holder's listing is known, the ticker is unresolved (never the dead name)."""
    with duckdb.connect(":memory:") as conn:
        configure_connection(conn)
        schema.init_schema(conn)
        early = datetime(2015, 1, 2, tzinfo=UTC)
        insert_row(
            conn,
            "listings",
            _fact(
                security_id="DEAD",
                ticker="XYZ",
                exchange="NYSE",
                class_title="Common Stock",
                valid_from=date(2015, 1, 2),
                known_at=early,
                source="edgar",
                provenance="filing",
            ),
        )
        last_bar = date(2020, 3, 2)
        insert_row(
            conn,
            "prices_daily",
            _fact(
                security_id="DEAD",
                session=last_bar,
                open=10.0,
                high=10.0,
                low=10.0,
                close=10.0,
                volume=1000,
                known_at=session_close(last_bar),
                source="alpaca",
                provenance="bar",
            ),
        )
        filed = datetime(2020, 3, 3, 21, 0, tzinfo=UTC)
        insert_row(
            conn,
            "delistings",
            _fact(
                security_id="DEAD",
                form="25",
                class_title="Common Stock",
                exchange="NYSE",
                filed_at=filed,
                effective_on=date(2020, 3, 13),
                known_at=filed,
                source="edgar",
                provenance="filing",
            ),
        )
        new_known = datetime(2021, 1, 4, 21, 0, tzinfo=UTC)
        insert_row(
            conn,
            "listings",
            _fact(
                security_id="NEWCO",
                ticker="XYZ",
                exchange="NYSE",
                class_title="Common Stock",
                valid_from=date(2021, 1, 4),
                known_at=new_known,
                source="edgar",
                provenance="filing",
            ),
        )
        # While DEAD still traded, the ticker is DEAD's.
        assert resolve_tickers_as_of(conn, session_close(last_bar), ["XYZ"], SETTINGS) == {
            "XYZ": "DEAD"
        }
        # After its end, before NEWCO is known: unresolved, not the dead name.
        assert (
            resolve_tickers_as_of(conn, datetime(2020, 6, 1, 21, tzinfo=UTC), ["XYZ"], SETTINGS)
            == {}
        )
        assert resolve_tickers_as_of(
            conn, datetime(2021, 2, 1, 21, tzinfo=UTC), ["XYZ"], SETTINGS
        ) == {"XYZ": "NEWCO"}


def test_a_signal_delay_reads_the_list_known_at_the_delayed_read(tmp_path: Path) -> None:
    """With `signal_delay_sessions = 1` the plan reads one rebalance session earlier, so a
    list stamped after that earlier read is not used."""
    path = _write(
        tmp_path / "delay.csv",
        [
            (datetime(2023, 12, 1, tzinfo=UTC), "A", "long", 0.3),
            (datetime(2024, 1, 30, tzinfo=UTC), "B", "long", 0.6),
        ],
    )
    provider = _provider()
    provider.members[date(2023, 12, 29)] = ["A", "B"]
    params = _params(path, strategy={"signal_delay_sessions": 1})
    assert plan(provider, params, DAY, family="external").targets == {"A": 0.3}
