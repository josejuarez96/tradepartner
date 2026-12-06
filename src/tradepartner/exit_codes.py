"""Exit code enums for the tradepartner CLI.

Values are pinned and must not change. The launchd jobs, the runbooks and
`dashboard/book_actions.py` read these numbers.
"""

import enum


class ExitCode(enum.IntEnum):
    """Main CLI exit codes.

    `WRITE_FAILED` and `NON_TRADING_DAY` share 3: a write failure ends a run,
    a non-trading day ends a `paper` command with nothing to do, and no command
    uses both. Keep both named so neither call site has to guess (issue #3651).
    """

    OK = 0
    FAILED = 1
    USAGE = 2
    WRITE_FAILED = 3
    NON_TRADING_DAY = 3
    REFUSED = 4
    LOCKED = 5
    NO_WINDOW = 6
    INTERRUPTED = 130


@enum.unique
class LotsReconcileExit(enum.IntEnum):
    """Exit codes of `paper lots-reconcile`, each distinct (plan T90)."""

    DIFFERENCE = 3
    UNKNOWN_EXPORT_FORMAT = 4
    NO_DISPOSALS = 5
    LOCKED = 6
    NO_WINDOW = 7
    NO_STORE = 8
    SCHEMA_VERSION = 9
