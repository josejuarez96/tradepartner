"""Tests that the shared backtest helpers have a single definition (issue #3664)."""

from tradepartner.backtest import frozen, hypothesis, lab, run, sweep


def test_each_helper_has_one_definition() -> None:
    """Each of the five shared helpers is defined once and imported at the other site."""
    assert sweep._flatten is hypothesis._flatten
    assert sweep._DATE_KEYS is hypothesis._DATE_KEYS
    assert sweep._canonical_json is frozen._canonical_json
    assert lab._on_store is run._on_store
    assert lab.DEFAULT_RUN_BY is run.DEFAULT_RUN_BY
