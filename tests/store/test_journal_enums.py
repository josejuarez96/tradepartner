"""Pin tests for the journal enums refactor (#3643).

These tests assert the exact closed-set tuples from main before any source edit.
They must pass before and after the refactor.
"""

import hashlib

from tradepartner.store import journal, schema


def test_the_closed_sets_are_exactly_todays_tuples() -> None:
    """Pin the current JOURNAL_ENUMS tuples and journal status tuples from main.

    These are the exact values on main at the time of the refactor.
    The test must pass before and after the StrEnum extraction.
    """
    # order_events.status — 11 values
    assert schema.JOURNAL_ENUMS[("order_events", "status")] == (
        "pending",
        "accepted",
        "replay",
        "cancel_requested",
        "cancel_noop",
        "cancel_failed",
        "filled",
        "expired",
        "rejected",
        "cancelled",
        "pending_unresolved",
    )

    # decisions.decision — 12 values
    assert schema.JOURNAL_ENUMS[("decisions", "decision")] == (
        "trade",
        "skip_below_minimum",
        "skip_untradable",
        "skip_below_one_share",
        "skip_delisted",
        "skip_zero",
        "dust",
        "override",
        "forced_exit",
        "skip_not_borrowable",
        "skip_short_price",
        "skip_restricted",
    )

    # decision_events.status — 2 values
    assert schema.JOURNAL_ENUMS[("decision_events", "status")] == (
        "skipped",
        "written_off",
    )

    # journal.TERMINAL_ORDER_STATUSES — 4 values
    assert journal.TERMINAL_ORDER_STATUSES == (
        "filled",
        "expired",
        "rejected",
        "cancelled",
    )

    # journal.ACKNOWLEDGED_ORDER_STATUSES — 6 values
    assert journal.ACKNOWLEDGED_ORDER_STATUSES == (
        "accepted",
        "replay",
        "filled",
        "expired",
        "rejected",
        "cancelled",
    )


def test_ddl_digest_is_unchanged() -> None:
    """Pin the SHA-256 of the three DDL strings that carry the CHECKs.

    The digest is computed from the concatenation of:
    - schema._CREATE_ORDER_EVENTS (line 2691)
    - schema._CREATE_DECISIONS (line 2717)
    - schema._CREATE_DECISION_EVENTS (line 2764)

    Their CHECK constraints come from schema._check (line 2543), which reads
    JOURNAL_ENUMS. This test proves the DDL text is identical before and after.
    """
    ddl = schema._CREATE_ORDER_EVENTS + schema._CREATE_DECISIONS + schema._CREATE_DECISION_EVENTS
    digest = hashlib.sha256(ddl.encode("utf-8")).hexdigest()
    # Computed on main (0c4d7f9f) before any edit
    assert digest == "cd419d4d459251bdcb069ce1e4d05a59fae8396389b395fef9ef743f02d689b4"


def test_each_enum_matches_its_closed_set() -> None:
    """Each StrEnum's values in order equal its JOURNAL_ENUMS tuple.

    This test fails on main because the module does not exist yet.
    After creating src/tradepartner/store/journal_enums.py it must pass.
    """
    from tradepartner.store import journal_enums

    order_event_status = tuple(m.value for m in journal_enums.OrderEventStatus)
    assert order_event_status == schema.JOURNAL_ENUMS[("order_events", "status")]

    decision_kind = tuple(m.value for m in journal_enums.DecisionKind)
    assert decision_kind == schema.JOURNAL_ENUMS[("decisions", "decision")]

    decision_event_status = tuple(m.value for m in journal_enums.DecisionEventStatus)
    assert decision_event_status == schema.JOURNAL_ENUMS[("decision_events", "status")]

    # TERMINAL_ORDER_EVENT_STATUSES is the subset of terminal statuses
    assert journal_enums.TERMINAL_ORDER_EVENT_STATUSES == (
        journal_enums.OrderEventStatus.FILLED,
        journal_enums.OrderEventStatus.EXPIRED,
        journal_enums.OrderEventStatus.REJECTED,
        journal_enums.OrderEventStatus.CANCELLED,
    )


def test_skip_restricted_reason_value() -> None:
    """The SKIP_RESTRICTED_REASON constant's value equals the enum member's value.

    This ensures the shared constant name used in ORDER_EVENT_REASONS,
    DECISION_EVENT_REASONS and DECISION_REASONS is consistent with the
    DecisionKind enum member.
    """
    from tradepartner.store import journal_enums

    assert journal_enums.DecisionKind.SKIP_RESTRICTED.value == schema.SKIP_RESTRICTED_REASON
