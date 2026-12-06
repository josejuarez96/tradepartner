"""Tests that the four asof readers require `settings` (no default)."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime

import pytest

from tradepartner.config import Settings
from tradepartner.store.asof import (
    price_jumps_as_of,
    sec_filing_events_as_of,
    sec_form4_transactions_as_of,
    unvalued_spin_offs_as_of,
)


def _settings() -> Settings:
    return Settings(_env_file=None)


@pytest.mark.parametrize(
    "fn",
    [
        price_jumps_as_of,
        sec_filing_events_as_of,
        sec_form4_transactions_as_of,
        unvalued_spin_offs_as_of,
    ],
)
def test_the_four_readers_refuse_a_call_without_settings(fn, fixture_store) -> None:
    """Each reader's `settings` parameter has no default, and calling without
    it raises `TypeError`."""
    sig = inspect.signature(fn)
    param = sig.parameters["settings"]
    assert param.default is inspect.Parameter.empty, (
        f"{fn.__name__}.settings still has a default: {param.default!r}"
    )

    t = datetime(2020, 1, 15, 20, 30, tzinfo=UTC)
    with pytest.raises(TypeError):
        fn(fixture_store, t)  # type: ignore[call-arg]
