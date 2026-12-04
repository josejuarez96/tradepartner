"""Tests for the dashboard shell (T21a).

Spec req 1 ("store busy" state when locked) and req 12 (Streamlit page,
read-only, with the busy state). `open_store_connection` is exercised
directly (no Streamlit dependency) for the connection/state logic itself;
headless render is exercised through `streamlit.testing.v1.AppTest`, which
imports and runs `tradepartner.dashboard.app` as a script, driving
`Settings` through the `STORE__PATH` environment variable the same way any
other `Settings()` caller would (see `tests/conftest.py`'s `settings`
fixture and `tests/test_config.py` for the same env-var pattern).
"""

from __future__ import annotations

import ast
import inspect
import re
import runpy
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import duckdb
import pytest
import streamlit as st
from dashboard_nav import NavCall, app_test, nav_calls_fixture  # noqa: F401
from streamlit.testing.v1 import AppTest

from tradepartner.config import Settings
from tradepartner.dashboard import book_page, home_page, override_page, research_page, theme
from tradepartner.dashboard.app import (
    StoreState,
    StoreUnavailable,
    _server_options_ok,
    open_store_connection,
)
from tradepartner.store import schema
from tradepartner.store.db import StoreLockedError, open_for_write

_APP_PATH = str(
    Path(__file__).resolve().parents[2] / "src" / "tradepartner" / "dashboard" / "app.py"
)
_CONFIG_TOML = Path(__file__).resolve().parents[2] / ".streamlit" / "config.toml"


_DASHBOARD_DIR = Path(_APP_PATH).parent

_TOP_TITLES = ["Home", "Desk", "Research", "Lab", "Books"]
_DETAIL_TITLES = [
    "Data health",
    "Backtest",
    "Trial registry",
    "Operations",
    "Trades",
    "Performance",
    "Override",
]


def _run_app(monkeypatch: pytest.MonkeyPatch, store_path: Path, page: str = "Home") -> AppTest:
    """Run the shell headless with `page` selected (`conftest.py` wraps `st.navigation`)."""
    monkeypatch.setenv("STORE__PATH", str(store_path))
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(store_path.parent / "does-not-exist.env"))
    monkeypatch.setenv("DASHBOARD_TEST_PAGE", page)
    at = app_test(_APP_PATH)
    at.run()
    return at


def _init_store(tmp_path: Path, name: str = "ok.duckdb") -> Path:
    store_path = tmp_path / name
    settings = Settings(_env_file=None, store={"path": str(store_path)})
    with open_for_write(settings) as conn:
        schema.init_schema(conn)
    return store_path


# --- open_store_connection (pure, no Streamlit) ---------------------------


def test_open_store_connection_no_store(settings: Settings) -> None:
    assert not Path(settings.store.path).exists()
    with open_store_connection(settings) as store:
        assert store == StoreUnavailable(StoreState.NO_STORE)


def test_open_store_connection_finds_a_home_named_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    named = Settings(_env_file=None, store={"path": "~/data/live.duckdb"})
    with open_for_write(
        Settings(_env_file=None, store={"path": str(home / "data/live.duckdb")})
    ) as conn:
        schema.init_schema(conn)
    with open_store_connection(named) as store:
        assert isinstance(store, duckdb.DuckDBPyConnection)


def test_open_store_connection_does_not_create_the_file(settings: Settings) -> None:
    with open_store_connection(settings):
        pass
    assert not Path(settings.store.path).exists()


def test_open_store_connection_ok_yields_a_usable_connection(settings: Settings) -> None:
    with open_for_write(settings) as conn:
        schema.init_schema(conn)

    with open_store_connection(settings) as store:
        assert isinstance(store, duckdb.DuckDBPyConnection)
        (count,) = store.execute("SELECT COUNT(*) FROM ingestion_runs").fetchone()  # type: ignore[misc]
        assert count == 0


def test_open_store_connection_busy_when_locked_same_process(settings: Settings) -> None:
    with open_for_write(settings) as conn:
        schema.init_schema(conn)

    writer = duckdb.connect(database=settings.store.path, read_only=False)
    try:
        with open_store_connection(settings) as store:
            assert store == StoreUnavailable(StoreState.BUSY)
    finally:
        writer.close()


def test_open_store_connection_unreadable_for_a_non_duckdb_file(settings: Settings) -> None:
    Path(settings.store.path).write_text("not a duckdb file, just plain text")

    with open_store_connection(settings) as store:
        assert isinstance(store, StoreUnavailable)
        assert store.state is StoreState.UNREADABLE
        assert store.detail


def test_open_store_connection_read_only_connection_rejects_writes(settings: Settings) -> None:
    """The connection `open_store_connection` yields is genuinely
    read-only (mirrors
    `tests/store/test_schema.py::test_open_read_only_cannot_write`)."""
    with open_for_write(settings) as conn:
        schema.init_schema(conn)

    with open_store_connection(settings) as store:
        assert isinstance(store, duckdb.DuckDBPyConnection)
        with pytest.raises(duckdb.Error):
            store.execute("CREATE TABLE should_not_exist (a INTEGER)")


def test_open_store_connection_propagates_page_body_errors(settings: Settings) -> None:
    """An exception raised while *using* the yielded connection must
    propagate unchanged, not be swallowed or turned into an `UNREADABLE`
    state — only an error raised while *opening* the connection is
    caught."""
    with open_for_write(settings) as conn:
        schema.init_schema(conn)

    class _PageBoom(Exception):
        pass

    with pytest.raises(_PageBoom), open_store_connection(settings) as store:
        assert isinstance(store, duckdb.DuckDBPyConnection)
        raise _PageBoom("simulated page-body failure")


def test_data_health_shows_busy_if_a_later_read_is_locked(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    import tradepartner.dashboard.app as app_module

    with open_for_write(settings) as conn:
        schema.init_schema(conn)
    real_open = app_module.open_read_only
    calls = 0
    shown: list[str] = []

    @contextmanager
    def lock_second_read(config: Settings) -> Iterator[duckdb.DuckDBPyConnection]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise StoreLockedError("writer acquired the store")
        with real_open(config) as conn:
            yield conn

    monkeypatch.setattr(app_module, "open_read_only", lock_second_read)
    monkeypatch.setattr(app_module, "render_busy", lambda _settings: shown.append("busy"))
    app_module._render_page(
        settings, "Data health", lambda conn, _settings: conn.execute("SELECT 1").fetchone()
    )
    assert calls == 2
    assert shown == ["busy"]


def test_dashboard_app_module_never_imports_open_for_write() -> None:
    """The shell must never be able to open a write connection at all:
    `open_for_write` is not even imported into `dashboard.app`, so no
    code path in this module can reach it."""
    import tradepartner.dashboard.app as app_module

    assert not hasattr(app_module, "open_for_write")


# --- import has no side effect --------------------------------------------


def test_importing_the_module_does_not_call_get_settings_or_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`render_app()` is guarded by `if __name__ == "__main__":`, so
    executing this file under any other module name — a plain `import`,
    or `runpy.run_path` with a non-`"__main__"` `run_name`, exactly as
    happens here — must not call `get_settings` (and so must not read the
    real `.env`) or touch the real store."""
    calls: list[None] = []

    import tradepartner.config as config_module

    def _spy_get_settings() -> Settings:
        calls.append(None)
        return config_module.Settings(_env_file=None)

    monkeypatch.setattr(config_module, "get_settings", _spy_get_settings)

    namespace = runpy.run_path(_APP_PATH, run_name="tradepartner.dashboard.app_reimport_probe")

    assert calls == []
    assert "render_app" in namespace  # the module body itself did execute


# --- headless render (streamlit.testing.v1.AppTest) -----------------------


def test_render_no_store_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    store_path = tmp_path / "no-store-here.duckdb"
    at = _run_app(monkeypatch, store_path)

    assert not at.exception
    assert not store_path.exists()
    assert any(
        "no store" in w.value.lower() or "run `tradepartner ingest`" in w.value for w in at.warning
    )


def test_render_busy_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    store_path = tmp_path / "busy.duckdb"
    settings = Settings(_env_file=None, store={"path": str(store_path)})
    with open_for_write(settings) as conn:
        schema.init_schema(conn)

    writer = duckdb.connect(database=str(store_path), read_only=False)
    try:
        at = _run_app(monkeypatch, store_path)
        assert not at.exception
        assert any("busy" in info.value.lower() for info in at.info)
    finally:
        writer.close()


def test_render_unreadable_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    store_path = tmp_path / "corrupt.duckdb"
    store_path.write_text("not a duckdb file, just plain text")

    at = _run_app(monkeypatch, store_path)

    assert not at.exception
    assert any("could not be read" in e.value.lower() for e in at.error)


def test_render_ok_state_builds_the_top_nav(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    nav_calls: list[NavCall],
) -> None:
    at = _run_app(monkeypatch, _init_store(tmp_path))

    assert not at.exception
    assert not at.warning
    assert not at.error
    assert not at.sidebar.radio
    [(pages, kwargs)] = nav_calls
    assert kwargs == {"position": "top"}
    assert {name: [p.title for p in group] for name, group in pages.items()} == {
        "": _TOP_TITLES,
        "Details": _DETAIL_TITLES,
    }
    assert [p.title for p in pages[""] if p.url_path == ""] == ["Home"]


def _bottom_bar_markup(at: AppTest) -> str:
    """The shell's one phone-bar `st.html` block (it carries `theme.PHONE_NAV_CLASS`)."""
    blocks = [str(b.value) for b in at.get("html") if theme.PHONE_NAV_CLASS in str(b.value)]
    assert len(blocks) == 1
    return blocks[0]


def test_bottom_bar_has_one_link_per_top_nav_page_and_the_top_nav_stays(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    nav_calls: list[NavCall],
) -> None:
    at = _run_app(monkeypatch, _init_store(tmp_path))
    assert not at.exception
    markup = _bottom_bar_markup(at)
    labels = re.findall(r"<a [^>]*>([^<]+)</a>", markup)
    assert labels == _TOP_TITLES
    hrefs = re.findall(r'href="([^"]*)"', markup)
    assert hrefs == ["/", "/desk", "/research", "/lab", "/books"]
    assert 'target="_self"' in markup
    # desktop keeps the top nav
    [(_pages, kwargs)] = nav_calls
    assert kwargs == {"position": "top"}


def test_bottom_bar_is_drawn_once_whichever_page_is_selected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store_path = _init_store(tmp_path)
    for page in ("Home", "Books", "Backtest"):
        at = _run_app(monkeypatch, store_path, page)
        assert not at.exception
        _bottom_bar_markup(at)


def test_bottom_bar_is_absent_when_the_server_options_are_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_get_option = st.get_option
    monkeypatch.setattr(
        st,
        "get_option",
        lambda key: "0.0.0.0" if key == "server.address" else real_get_option(key),
    )
    at = _run_app(monkeypatch, _init_store(tmp_path))
    assert at.error
    assert not [b for b in at.get("html") if theme.PHONE_NAV_CLASS in str(b.value)]


def test_home_and_books_route_with_the_final_signature(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store_path = _init_store(tmp_path)
    for module in (home_page, book_page):
        assert list(inspect.signature(module.render).parameters) == ["conn", "settings"]
    at = _run_app(monkeypatch, store_path, "Home")
    assert not at.exception
    at = _run_app(monkeypatch, store_path, "Books")
    assert not at.exception
    # T276 filled the Book page: an empty store says no book has started
    assert any("no book has started" in i.value.lower() for i in at.info)


def test_research_tab_renders_the_research_page_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store_path = _init_store(tmp_path)
    seen: list[object] = []
    monkeypatch.setattr(research_page, "render", lambda conn: seen.append(conn))

    at = _run_app(monkeypatch, store_path, "Research")

    assert not at.exception
    assert len(seen) == 1
    assert isinstance(seen[0], duckdb.DuckDBPyConnection)


@pytest.mark.parametrize("page", ["Data health", "Operations", "Override"])
def test_details_pages_render_with_the_one_connection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, page: str
) -> None:
    at = _run_app(monkeypatch, _init_store(tmp_path), page)
    assert not at.exception


def test_each_render_opens_one_read_only_connection_and_closes_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import tradepartner.store.db as db_module

    store_path = _init_store(tmp_path)
    real_open = db_module.open_read_only
    opened: list[duckdb.DuckDBPyConnection] = []

    @contextmanager
    def _spy_open(settings: Settings) -> Iterator[duckdb.DuckDBPyConnection]:
        with real_open(settings) as conn:
            opened.append(conn)
            yield conn

    monkeypatch.setattr(db_module, "open_read_only", _spy_open)
    at = _run_app(monkeypatch, store_path, "Books")

    assert not at.exception
    [conn] = opened
    with pytest.raises(duckdb.Error):
        conn.execute("SELECT 1")  # closed once the page has drawn


def test_dashboard_modules_never_open_a_store_connection_or_write() -> None:
    """Module-wide guard: no module in `dashboard/` (the later pages included) opens a
    connection itself, imports `open_for_write`, or runs a write statement. The
    Override submit is the one write, and goes through T64b's writer, not SQL here."""
    forbidden_names = {"open_for_write", "open_read_only", "connect"}
    write_sql = ("INSERT ", "UPDATE ", "DELETE ", "CREATE ", "DROP ", "ALTER ")
    offenders: list[str] = []
    for path in sorted(_DASHBOARD_DIR.glob("*.py")):
        if path.name == "app.py":
            continue  # the shell opens the one read-only connection; tested above
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names = {alias.name for alias in node.names}
                if names & {"open_for_write"}:
                    offenders.append(f"{path.name}:{node.lineno} imports open_for_write")
            elif isinstance(node, ast.Call):
                func = node.func
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if called in forbidden_names and path.name != "override_page.py":
                    offenders.append(f"{path.name}:{node.lineno} calls {called}")
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value.lstrip().upper().startswith(write_sql)
            ):
                offenders.append(f"{path.name}:{node.lineno} write SQL")
    assert offenders == []


def test_a_stray_outcome_shows_only_once_the_override_page_is_selected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`show_outcome` is only called when the Override page is selected
    (module docstring): an `Outcome` left in `session_state` while another
    page is showing does not bleed onto that other page, and is still
    shown, once, the next time Override is selected, since `show_outcome`
    pops rather than peeks. Each page runs in its own `AppTest`, which seeds the
    outcome after the first run."""
    store_path = _init_store(tmp_path, "outcome-scoped.duckdb")
    outcome = override_page.Outcome(
        override_page.OutcomeStatus.WRITTEN, "Override 1 written: exclude_name."
    )

    at = _run_app(monkeypatch, store_path, "Data health")
    at.session_state[override_page.OUTCOME_KEY] = outcome
    at.run()
    assert not at.exception
    assert not any("written" in s.value.lower() for s in at.success)

    at = _run_app(monkeypatch, store_path, "Override")
    at.session_state[override_page.OUTCOME_KEY] = outcome
    at.run()
    assert not at.exception
    assert any("written" in s.value.lower() for s in at.success)


# --- server options (ADR 0011, #273) ---------------------------------------


def test_config_toml_pins_localhost_and_no_telemetry() -> None:
    config = tomllib.loads(_CONFIG_TOML.read_text(encoding="utf-8"))
    assert config["server"]["address"] == "localhost"
    assert config["browser"]["gatherUsageStats"] is False


@pytest.mark.parametrize(
    ("address", "gather_usage_stats", "allowed_hosts", "expected"),
    [
        ("localhost", False, ["localhost"], True),
        ("127.0.0.1", False, ["localhost", "127.0.0.1"], True),
        ("localhost", False, ["LOCALHOST"], True),
        ("0.0.0.0", False, ["localhost"], False),
        (None, False, ["localhost"], False),
        ("localhost", True, ["localhost"], False),
        ("localhost", None, ["localhost"], False),
        ("localhost", False, [], False),
        ("localhost", False, ["*"], False),
        ("localhost", False, ["evil.example"], False),
        ("localhost", False, ["localhost", "*"], False),
        ("localhost", False, ["*.x"], False),
        ("localhost", False, None, False),
    ],
)
def test_server_options_ok(
    address: str | None,
    gather_usage_stats: bool | None,
    allowed_hosts: list[str] | None,
    expected: bool,
) -> None:
    ok, message = _server_options_ok(address, gather_usage_stats, allowed_hosts)
    assert ok is expected
    assert bool(message) is not expected


def test_render_app_refuses_without_allowed_hosts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    nav_calls: list[NavCall],
) -> None:
    """An empty Host allow-list accepts any Host (a DNS-rebound name), so the shell
    shows only the refusal and never builds its navigation (#3588)."""
    store_path = tmp_path / "ok.duckdb"
    settings = Settings(_env_file=None, store={"path": str(store_path)})
    with open_for_write(settings) as conn:
        schema.init_schema(conn)

    real_get_option = st.get_option
    monkeypatch.setattr(
        st,
        "get_option",
        lambda key: [] if key == "server.allowedHosts" else real_get_option(key),
    )
    at = _run_app(monkeypatch, store_path)

    assert not at.exception
    assert any("server.allowedhosts" in e.value.lower() for e in at.error)
    assert nav_calls == []


def test_render_app_refuses_when_server_options_differ(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    nav_calls: list[NavCall],
) -> None:
    """A running override (`STREAMLIT_SERVER_ADDRESS`, a CLI flag) that opens
    `server.address` to another interface must stop the render, not just the
    file on disk (ADR 0011 point 3)."""
    store_path = tmp_path / "ok.duckdb"
    settings = Settings(_env_file=None, store={"path": str(store_path)})
    with open_for_write(settings) as conn:
        schema.init_schema(conn)

    real_get_option = st.get_option

    def _fake_get_option(key: str) -> object:
        if key == "server.address":
            return "0.0.0.0"
        return real_get_option(key)

    monkeypatch.setattr(st, "get_option", _fake_get_option)
    at = _run_app(monkeypatch, store_path)

    assert not at.exception
    assert any("refusing to render" in e.value.lower() for e in at.error)
    assert nav_calls == []


def test_render_app_renders_when_server_options_match(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    nav_calls: list[NavCall],
) -> None:
    """The default (unpatched) options come from the real `.streamlit/config.toml`,
    which this test pins matches ADR 0011, so the shell renders as normal."""
    store_path = tmp_path / "ok.duckdb"
    settings = Settings(_env_file=None, store={"path": str(store_path)})
    with open_for_write(settings) as conn:
        schema.init_schema(conn)

    at = _run_app(monkeypatch, store_path)

    assert not at.exception
    assert not at.error
    assert len(nav_calls) == 1
