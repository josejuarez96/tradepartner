"""StrEnum definitions for journal closed sets (#3643).

This module is the single source of truth for order-event and decision statuses.
Values are unchanged from the original string tuples in schema.JOURNAL_ENUMS.
"""

from enum import StrEnum


class OrderEventStatus(StrEnum):
    """Status values for `order_events.status` (11 values)."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    REPLAY = "replay"
    CANCEL_REQUESTED = "cancel_requested"
    CANCEL_NOOP = "cancel_noop"
    CANCEL_FAILED = "cancel_failed"
    FILLED = "filled"
    EXPIRED = "expired"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    PENDING_UNRESOLVED = "pending_unresolved"


class DecisionKind(StrEnum):
    """Decision values for `decisions.decision` (12 values)."""

    TRADE = "trade"
    SKIP_BELOW_MINIMUM = "skip_below_minimum"
    SKIP_UNTRADABLE = "skip_untradable"
    SKIP_BELOW_ONE_SHARE = "skip_below_one_share"
    SKIP_DELISTED = "skip_delisted"
    SKIP_ZERO = "skip_zero"
    DUST = "dust"
    OVERRIDE = "override"
    FORCED_EXIT = "forced_exit"
    SKIP_NOT_BORROWABLE = "skip_not_borrowable"
    SKIP_SHORT_PRICE = "skip_short_price"
    SKIP_RESTRICTED = "skip_restricted"


class DecisionEventStatus(StrEnum):
    """Status values for `decision_events.status` (2 values)."""

    SKIPPED = "skipped"
    WRITTEN_OFF = "written_off"


# Terminal order-event statuses (subset of OrderEventStatus)
TERMINAL_ORDER_EVENT_STATUSES: tuple[OrderEventStatus, ...] = (
    OrderEventStatus.FILLED,
    OrderEventStatus.EXPIRED,
    OrderEventStatus.REJECTED,
    OrderEventStatus.CANCELLED,
)
