"""`tradepartner picks stop|resume|reconcile|status`: the I/O edge of the pick book's guard
(`picks.guard` for the derived switch, `picks.reconcile` for the broker comparison)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from tradepartner.config import RiskConfig, Settings
from tradepartner.execution.lock import LockHeld, run_lock
from tradepartner.picks import guard, reconcile
from tradepartner.picks.commands import BrokerFactory, picks_dir, reconcile_now
from tradepartner.picks.rules import PicksConfig, Refused


def stop_book(
    book: str | None,
    reason: str,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
) -> None:
    """Engage the book's switch by hand. Takes no lock, so it works mid-run."""
    cfg = PicksConfig().select(book or "slow")
    book = cfg.book
    if not reason.strip():
        raise Refused("refused: --reason is required")
    s = settings()
    directory = picks_dir(s, cfg)
    guard.append(directory, book, "stop", clock(), alert_to=s, reason=reason.strip())
    out(f"book {book}: stopped by hand ({reason.strip()}); `picks run` submits nothing")


def resume_book(
    book: str | None,
    reason: str,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    broker: BrokerFactory,
    out: Callable[[str], None],
) -> None:
    """Release an engaged switch: the only way out, recorded with the reason and the account
    equity the drawdown peak and the loss reference reset to."""
    s, cfg = settings(), PicksConfig().select(book or "slow")
    book = cfg.book
    if not reason.strip():
        raise Refused("refused: --reason is required")
    directory = picks_dir(s, cfg)
    try:
        with run_lock(s, cfg.book_id):
            state = guard.derive(guard.rows(directory, book), guard.GuardConfig())
            if not state.engaged:
                raise Refused(f"refused: book {book} is not stopped")
            b = broker(s, clock, cfg.book_id)
            equity = b.account().equity
            voided = reconcile.void_missing(b, directory, book, clock())
            if equity <= 0:
                raise Refused(f"refused: account equity {equity} is not positive")
            guard.append(
                directory,
                book,
                "resume",
                clock(),
                alert_to=s,
                reason=reason.strip(),
                equity=equity,
                released=state.cause,
                voided_orders=voided,
            )
    except LockHeld as err:
        raise Refused(f"refused: {err}") from None
    out(f"book {book}: resumed ({state.cause} released); reference reset to ${equity:,.2f}")


def reconcile_book(
    book: str | None,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    broker: BrokerFactory,
    out: Callable[[str], None],
) -> None:
    """Compare the book with the broker, record the result, and on a break engage the
    switch and exit non-zero."""
    s, cfg = settings(), PicksConfig().select(book or "slow")
    book = cfg.book
    directory = picks_dir(s, cfg)
    try:
        with run_lock(s, cfg.book_id):
            now = clock()
            breaks = reconcile_now(s, directory, cfg, broker(s, clock, cfg.book_id), now)
            if (
                breaks
                and not guard.derive(guard.rows(directory, book), guard.GuardConfig()).engaged
            ):
                guard.engage_on_breaks(directory, book, breaks, now, alert_to=s)
    except LockHeld as err:
        raise Refused(f"refused: {err}") from None
    problem = reconcile.fills_file_problem(directory, book)
    note = [f"ATTENTION fills store: {problem}"] if problem else []
    if not breaks:
        out(f"book {book}: reconciled, no breaks")
        for line in note:
            out(line)
        return
    raise Refused(
        *[f"BREAK {b.kind} {b.symbol}: {b.detail}" for b in breaks],
        f"book {book}: {len(breaks)} break(s); kill switch engaged",
        *note,
    )


def status_book(
    book: str | None,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    broker: BrokerFactory,
    out: Callable[[str], None],
) -> None:
    """Print positions, cash, switch state and cause, last reconcile and last run (reads
    only)."""
    s, cfg = settings(), PicksConfig().select(book or "slow")
    book = cfg.book
    directory = picks_dir(s, cfg)
    gcfg = guard.GuardConfig()
    state = guard.derive(guard.rows(directory, book), gcfg)
    b = broker(s, clock, cfg.book_id)
    account = b.account()
    out(f"book {book}: equity ${account.equity:,.2f}, cash ${account.cash:,.2f}")
    held = sorted(b.positions().items())
    out("positions: " + (", ".join(f"{k} {p.quantity:g}" for k, p in held) or "none"))
    out(guard.explain(state) if state.engaged else "kill switch: open")
    if state.reference is not None and state.high_water is not None:
        out(
            f"reference ${state.reference:,.2f}, high-water ${state.high_water:,.2f}; "
            f"limits: drawdown {gcfg.drawdown_limit(RiskConfig()):.0%}, "
            f"hard loss {gcfg.hard_loss_line:.0%}"
        )
    last = reconcile.last_result(directory, book)
    if last is None:
        out("last reconcile: never")
    else:
        raw = last["breaks"]
        n = len(raw) if isinstance(raw, list) else 0
        out(f"last reconcile: {last['at']} {'ok' if last['ok'] else f'{n} break(s)'}")
    out(f"last run: {state.last_run or 'never'}")
