"""Tests for `FailedFilingsStore` (issue #3641)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from edgar_transport import edgar_settings

from tradepartner.adapters.edgar_failure_store import FailedFilingsStore
from tradepartner.adapters.edgar_source import EdgarFilingSource


def test_store_round_trips_and_refuses_a_broken_file(tmp_path: Path) -> None:
    """The store loads empty when the file is absent; saves and reloads an
    entry; a version mismatch loads empty; non-JSON and non-object raise
    ValueError naming the path with "fix it by hand"; entries() reads the file
    once (second call returns the cached dict)."""
    store = FailedFilingsStore(tmp_path, version=lambda: 1)

    # Absent file -> empty
    assert store.entries() == {}

    # Save an entry and reload
    store.save({"0000000000-26-000001": {"count": 2}})
    fresh = FailedFilingsStore(tmp_path, version=lambda: 1)
    assert fresh.entries() == {"0000000000-26-000001": {"count": 2}}

    # Version mismatch -> empty
    path = tmp_path / "failed_filings.json"
    path.write_text(json.dumps({"version": 2, "entries": {"0000000000-26-000001": {"count": 2}}}))
    assert FailedFilingsStore(tmp_path, version=lambda: 1).entries() == {}

    # Non-JSON file -> ValueError with "fix it by hand"
    path.write_text("not json")
    with pytest.raises(ValueError, match=r"fix it by hand"):
        FailedFilingsStore(tmp_path, version=lambda: 1).entries()

    # Non-object JSON -> ValueError with "fix it by hand"
    path.write_text(json.dumps(["not", "an", "object"]))
    with pytest.raises(ValueError, match=r"fix it by hand"):
        FailedFilingsStore(tmp_path, version=lambda: 1).entries()

    # entries() caches: second call returns cached dict without re-reading
    path.write_text(json.dumps({"version": 1, "entries": {"a": {"count": 1}}}))
    store2 = FailedFilingsStore(tmp_path, version=lambda: 1)
    first = store2.entries()
    # Mutate the returned dict to verify it's the same object on second call
    first["mutated"] = True
    second = store2.entries()
    assert second is first
    assert "mutated" in second


def test_facade_and_store_share_one_cache(tmp_path: Path) -> None:
    """On an EdgarFilingSource, assigning to _failed_filings_cache makes
    _failure_store() return that dict, and _failed_filings_cache is
    source._failures.cache."""
    settings = edgar_settings(tmp_path)
    source = EdgarFilingSource(settings, clock=lambda: datetime.now(UTC))

    # Assigning to the property updates the store's cache
    source._failed_filings_cache = {"a": {"count": 1}}
    assert source._failure_store() == {"a": {"count": 1}}
    assert source._failed_filings_cache is source._failures.cache


def test_accepted_needs_the_same_error_class_and_hash(tmp_path: Path) -> None:
    """accepted() is True only when error_class and message_hash both match
    the stored entry."""
    store = FailedFilingsStore(tmp_path, version=lambda: 1)
    store.save({"acc1": {"error_class": "ValueError", "message_hash": "abc123", "accepted": True}})
    store.cache = None  # save() leaves the cache alone: re-read from disk

    # Same error class and hash -> accepted
    assert store.accepted("acc1", "ValueError", "abc123") is True

    # Different error class -> not accepted
    assert store.accepted("acc1", "TypeError", "abc123") is False

    # Different hash -> not accepted
    assert store.accepted("acc1", "ValueError", "def456") is False

    # Missing entry -> not accepted
    assert store.accepted("missing", "ValueError", "abc123") is False

    # Entry exists but not accepted
    store.save({"acc2": {"error_class": "ValueError", "message_hash": "abc123", "accepted": False}})
    store.cache = None  # save() leaves the cache alone: re-read from disk
    assert store.accepted("acc2", "ValueError", "abc123") is False


def test_a_collision_entry_is_never_quarantined(tmp_path: Path) -> None:
    """quarantined() returns False for entries with kind='collision' or
    kind='transient', regardless of count."""
    store = FailedFilingsStore(tmp_path, version=lambda: 1)

    # Collision kind -> never quarantined
    store.save({"acc1": {"count": 100, "kind": "collision"}})
    store.cache = None  # save() leaves the cache alone: re-read from disk
    assert store.quarantined("acc1", max_failures=5) is False

    # Transient kind -> never quarantined
    store.save({"acc2": {"count": 100, "kind": "transient"}})
    store.cache = None  # save() leaves the cache alone: re-read from disk
    assert store.quarantined("acc2", max_failures=5) is False

    # Fetch kind with count >= max_failures -> quarantined
    store.save({"acc3": {"count": 5, "kind": "fetch"}})
    store.cache = None  # save() leaves the cache alone: re-read from disk
    assert store.quarantined("acc3", max_failures=5) is True

    # Fetch kind with count < max_failures -> not quarantined
    store.save({"acc4": {"count": 4, "kind": "fetch"}})
    store.cache = None  # save() leaves the cache alone: re-read from disk
    assert store.quarantined("acc4", max_failures=5) is False

    # Missing entry -> not quarantined
    assert store.quarantined("missing", max_failures=5) is False
