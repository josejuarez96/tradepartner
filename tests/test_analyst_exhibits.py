"""Offline recorded EDGAR filing index and documents for analyst exhibit reads."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.adapters import edgar_raw
from tradepartner.research_tools import text as t
from tradepartner.research_tools import tools

FIXTURES = Path(__file__).parent / "fixtures" / "edgar"
ACCESSION = "0000320193-24-000121"


@pytest.fixture
def edgar(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Replace every possible EDGAR request with recorded fixture content."""
    monkeypatch.setenv("TRADEPARTNER_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("STORE__PATH", str(tmp_path / "store.duckdb"))
    monkeypatch.setenv("SEC_EDGAR_USER_AGENT", "Test Owner test@example.com")
    recent = {
        "form": ["8-K"],
        "filingDate": ["2024-10-20"],
        "acceptanceDateTime": ["2024-10-20T21:10:15.000Z"],
        "accessionNumber": [ACCESSION],
        "primaryDocument": ["e.htm"],
    }
    monkeypatch.setattr(
        edgar_raw, "submissions_status", lambda *a, **k: (200, {"filings": {"recent": recent}})
    )
    names = [
        item["name"]
        for item in json.loads((FIXTURES / "analyst_8k_index.json").read_text())["directory"][
            "item"
        ]
    ]
    monkeypatch.setattr(edgar_raw, "filing_index", lambda *a, **k: names)
    fetched: list[str] = []

    def head(cik: str, accession: str, filename: str, **kwargs: Any) -> bytes:
        assert cik == "320193" and accession == ACCESSION
        fetched.append(filename)
        kwargs["on_status"](200)
        files = {
            "0000320193-24-000121-index.htm": "analyst_8k_index.htm",
            "e.htm": "analyst_8k_main.htm",
            "ex99-1.htm": "analyst_8k_ex99_1.htm",
            "ex99-2.htm": "analyst_8k_ex99_1.htm",
        }
        return (FIXTURES / files[filename]).read_bytes()[: kwargs["max_bytes"]]

    monkeypatch.setattr(edgar_raw, "filing_document_head", head)
    return fetched


def run(*args: str) -> Any:
    """Invoke the public analyst CLI."""
    return CliRunner().invoke(
        cli.make_app(), ["analyst", "filing", "--accession", ACCESSION, *args]
    )


def test_exhibit_991_is_readable(edgar: list[str]) -> None:
    out = run("--exhibit", "99.1", "--json")
    assert out.exit_code == 0, out.output
    payload = json.loads(out.stdout)
    assert payload["notice"] == t.MARKER
    assert "Revenue rose to $50 million" in payload["data"]["text"]
    assert "steal()" not in payload["data"]["text"]
    assert "2024-10-20T21:10:15.000Z" in out.stdout
    assert edgar[-1] == "ex99-1.htm"


def test_exhibit_list_shows_documents(edgar: list[str]) -> None:
    out = run("--exhibit", "list")
    assert out.exit_code == 0, out.output
    assert "EX-99.1" in out.stdout and "Earnings press release" in out.stdout
    assert "45000" in out.stdout and "8-K" in out.stdout
    assert "ex99-1.htm" not in edgar


def test_unknown_exhibit_refuses_without_fetch(edgar: list[str]) -> None:
    out = run("--exhibit", "99.3")
    assert out.exit_code == 1
    assert "99.3" in out.output and "not in" in out.output.lower()
    assert "ex99-1.htm" not in edgar


def test_outside_sec_archive_link_refuses(
    monkeypatch: pytest.MonkeyPatch, edgar: list[str]
) -> None:
    original = edgar_raw.filing_document_head

    def bad_index(cik: str, accession: str, filename: str, **kwargs: Any) -> bytes:
        if filename.endswith("-index.htm"):
            kwargs["on_status"](200)
            return (
                (FIXTURES / "analyst_8k_index.htm")
                .read_bytes()
                .replace(b'href="ex99-1.htm"', b'href="https://evil.example/press.htm"')
            )
        return original(cik, accession, filename, **kwargs)

    monkeypatch.setattr(edgar_raw, "filing_document_head", bad_index)
    out = run("--exhibit", "99.1")
    assert out.exit_code == 1 and "unsafe" in out.output.lower()
    assert "ex99-1.htm" not in edgar


def test_exhibit_size_cap(monkeypatch: pytest.MonkeyPatch, edgar: list[str]) -> None:
    original = edgar_raw.filing_document_head
    limits: list[int] = []

    def checked_head(cik: str, accession: str, filename: str, **kwargs: Any) -> bytes:
        if filename == "ex99-1.htm":
            limits.append(kwargs["max_bytes"])
        return original(cik, accession, filename, **kwargs)

    monkeypatch.setattr(edgar_raw, "filing_document_head", checked_head)
    out = run("--exhibit", "99.1", "--max-chars", "25")
    assert out.exit_code == 0, out.output
    assert "[TRUNCATED at 25 characters]" in out.stdout
    assert limits == [tools.MAX_DOCUMENT_BYTES]


def test_8k_section_hints_at_exhibits(edgar: list[str]) -> None:
    out = run("--section", "8k")
    assert out.exit_code == 0, out.output
    assert "Item 2.02" in out.stdout
    assert "EX-99.1" in out.stdout and "EX-99.2" in out.stdout
    assert "--exhibit" in out.stdout
    assert "2024-10-20T21:10:15.000Z" in out.stdout


def _ixbrl_index(monkeypatch: pytest.MonkeyPatch, edgar: list[str]) -> None:
    original = edgar_raw.filing_document_head
    folder = "/Archives/edgar/data/320193/000032019324000121/"

    def ix_index(cik: str, accession: str, filename: str, **kwargs: Any) -> bytes:
        if filename.endswith("-index.htm"):
            kwargs["on_status"](200)
            raw = (FIXTURES / "analyst_8k_index.htm").read_bytes()
            for name in (b"e.htm", b"ex99-1.htm", b"ex99-2.htm"):
                raw = raw.replace(
                    b'<a href="' + name + b'">' + name + b"</a>",
                    b'<a href="/ix?doc=' + folder.encode() + name + b'">' + name + b"</a> iXBRL",
                )
            return raw
        return original(cik, accession, filename, **kwargs)

    monkeypatch.setattr(edgar_raw, "filing_document_head", ix_index)


def test_inline_xbrl_index_rows_are_accepted(
    monkeypatch: pytest.MonkeyPatch, edgar: list[str]
) -> None:
    _ixbrl_index(monkeypatch, edgar)
    assert run("--section", "8k").exit_code == 0
    out = run("--exhibit", "99.1")
    assert out.exit_code == 0, out.output
    assert edgar[-1] == "ex99-1.htm"


def test_ix_link_to_other_document_refuses(
    monkeypatch: pytest.MonkeyPatch, edgar: list[str]
) -> None:
    original = edgar_raw.filing_document_head

    def bad(cik: str, accession: str, filename: str, **kwargs: Any) -> bytes:
        if filename.endswith("-index.htm"):
            kwargs["on_status"](200)
            return (
                (FIXTURES / "analyst_8k_index.htm")
                .read_bytes()
                .replace(b'href="ex99-1.htm"', b'href="/ix?doc=/Archives/edgar/data/1/2/x.htm"')
            )
        return original(cik, accession, filename, **kwargs)

    monkeypatch.setattr(edgar_raw, "filing_document_head", bad)
    out = run("--exhibit", "99.1")
    assert out.exit_code == 1 and "unsafe" in out.output.lower()


def test_failed_index_only_drops_the_8k_hint(
    monkeypatch: pytest.MonkeyPatch, edgar: list[str]
) -> None:
    def broken(*a: Any, **k: Any) -> list[str]:
        raise ValueError("malformed filing index.json")

    monkeypatch.setattr(edgar_raw, "filing_index", broken)
    out = run("--section", "8k")
    assert out.exit_code == 0, out.output
    assert "Item 2.02" in out.stdout and "--exhibit" not in out.stdout
    assert run("--exhibit", "list").exit_code == 1
