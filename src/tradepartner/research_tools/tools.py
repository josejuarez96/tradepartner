"""The six research commands as plain functions: fetch, clean, bound, return.

Arguments are tickers, accessions, series ids, section names and dates only; each is
validated here, so no argument can name a host or path. Adapters build their own URLs.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

import httpx

from tradepartner.adapters import alpaca_raw, edgar_raw, fred_raw
from tradepartner.config import Settings
from tradepartner.research_tools import text as t

#: Output bounds (characters). Whole-output cap applies after per-command bounds.
MAX_OUTPUT_CHARS = 60_000
DEFAULT_FILING_CHARS = 20_000
MAX_FILING_CHARS = 50_000
#: Bytes streamed from one filing document before cleaning (cap, not a target).
MAX_DOCUMENT_BYTES = 8_000_000
MAX_ROWS = 100
MAX_SERIES_ROWS = 250
FIELD_CHARS = 600
SUMMARY_CHARS = 1_500
SNIPPET_CHARS = 300
DEFAULT_FORMS = ("10-K", "10-Q", "8-K")
#: Older submissions pages fetched at most when a filing is not in the recent list.
MAX_OLDER_PAGES = 50

_TICKER = re.compile(r"[A-Za-z][A-Za-z0-9.\-]{0,9}")
_SERIES = re.compile(r"[A-Za-z0-9_]{1,40}")
_FORM = re.compile(r"[A-Za-z0-9/\-]{1,12}")
_RUN_ID = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_QUERY_MAX = 200
_EXHIBIT = re.compile(r"99\.\d+", re.I)
_EXHIBIT_TYPE = re.compile(r"EX-99\.\d+", re.I)
_IXBRL_BADGE = re.compile(r"\s+iXBRL\s*$", re.I)
_MAX_INDEX_ROWS = 200


class ResearchToolError(Exception):
    """A refused or failed command: bad argument, unknown ticker, source unreachable."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class ToolResult:
    """What a command returns: `lines` for text mode, `data` for JSON, the HTTP `status`."""

    data: Any
    lines: list[str] = field(default_factory=list)
    status: int = 200


def _sdk_status(exc: Exception) -> int:
    """The HTTP status an SDK or HTTP error carries, else 0."""
    for obj in (exc, getattr(exc, "response", None)):
        code = getattr(obj, "status_code", None)
        if isinstance(code, int):
            return code
    return 0


def validate_run_id(run_id: str | None) -> str | None:
    """`run_id` as given if it is a short slug, else a refusal."""
    if run_id is not None and not _RUN_ID.fullmatch(run_id):
        raise ResearchToolError("--run-id must be 1-64 of letters, digits, _ . -")
    return run_id


def render(result: ToolResult, *, as_json: bool) -> str:
    """The output text: the marker first, then the bounded body (text or JSON)."""
    if as_json:
        body = json.dumps({"notice": t.MARKER, "data": result.data}, indent=1, default=str)
        if len(body) > MAX_OUTPUT_CHARS:
            body = json.dumps(
                {
                    "notice": t.MARKER,
                    "truncated": True,
                    "data": "output exceeded the cap; narrow with --limit or --max-chars",
                }
            )
        return body
    body, _ = t.bound("\n".join(result.lines), MAX_OUTPUT_CHARS)
    return f"{t.MARKER}\n{body}"


def _ticker(value: str) -> str:
    if not _TICKER.fullmatch(value):
        raise ResearchToolError(f"not a ticker: {value[:20]!r}")
    return value.upper()


def _date(value: str | None, name: str) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ResearchToolError(f"{name} must be YYYY-MM-DD") from None


def _limit(value: int) -> int:
    if not 1 <= value <= MAX_ROWS:
        raise ResearchToolError(f"--limit must be 1 to {MAX_ROWS}")
    return value


def _cik(ticker: str, settings: Settings, client: httpx.Client | None) -> str:
    status, payload = edgar_raw.company_tickers_status(settings=settings, client=client)
    if status != 200:
        raise ResearchToolError(f"EDGAR ticker list answered HTTP {status}", status)
    fields = payload["fields"]
    ci, ti = fields.index("cik"), fields.index("ticker")
    for row in payload["data"]:
        if str(row[ti]).upper() == ticker:
            return str(int(row[ci]))
    raise ResearchToolError(f"no SEC registrant for ticker {ticker}")


_ROW_KEYS = ("form", "filingDate", "acceptanceDateTime", "accessionNumber", "primaryDocument")
#: Submissions columns read when present; `items` (the 8-K item numbers) is optional.
_OPTIONAL_ROW_KEYS = ("items",)


def _rows(block: dict[str, Any]) -> list[dict[str, str]]:
    """Rows of one submissions block; a malformed page is a clean refusal, not a traceback."""
    try:
        count = len(block["accessionNumber"])
        present = [k for k in _OPTIONAL_ROW_KEYS if k in block]
        return [{k: str(block[k][i]) for k in (*_ROW_KEYS, *present)} for i in range(count)]
    except (KeyError, IndexError, TypeError) as exc:
        raise ResearchToolError(
            f"EDGAR returned a malformed submissions page ({type(exc).__name__})"
        ) from None


def _submissions(cik: str, settings: Settings, client: httpx.Client | None) -> dict[str, Any]:
    status, payload = edgar_raw.submissions_status(cik, settings=settings, client=client)
    if status != 200:
        raise ResearchToolError(f"EDGAR submissions for CIK {cik} answered HTTP {status}", status)
    return dict(payload)


def _filings_block(payload: dict[str, Any]) -> dict[str, Any]:
    """The `filings` mapping of a submissions payload, or a clean refusal."""
    block = payload.get("filings")
    if not isinstance(block, dict):
        raise ResearchToolError("EDGAR returned a malformed submissions page (filings)")
    return block


def _page_names(block: dict[str, Any]) -> list[str]:
    """The older-page names of a `filings` block; a malformed `files` list is a clean refusal."""
    files = block.get("files", [])
    try:
        return [str(page["name"]) for page in files[:MAX_OLDER_PAGES]]
    except (KeyError, TypeError) as exc:
        raise ResearchToolError(
            f"EDGAR returned a malformed submissions page (files, {type(exc).__name__})"
        ) from None


def _recent(cik: str, settings: Settings, client: httpx.Client | None) -> list[dict[str, str]]:
    return _rows(_filings_block(_submissions(cik, settings, client))["recent"])


def _find_filing(
    cik: str, accession: str, settings: Settings, client: httpx.Client | None
) -> dict[str, str] | None:
    """The filing's row: from the recent list, else from the older pages the issuer's
    submissions name (`search` can return filings that have left the recent list), at most
    `MAX_OLDER_PAGES` of them."""
    filings = _filings_block(_submissions(cik, settings, client))
    for row in _rows(filings["recent"]):
        if row["accessionNumber"] == accession:
            return row
    for name in _page_names(filings):
        older = edgar_raw.submissions_page(name, settings=settings, client=client)
        for row in _rows(older):
            if row["accessionNumber"] == accession:
                return row
    return None


def _doc_url(cik: str, row: dict[str, str]) -> str:
    return (
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
        f"{row['accessionNumber'].replace('-', '')}/{row['primaryDocument']}"
    )


@dataclass(frozen=True)
class _FilingDocument:
    description: str
    filename: str
    kind: str
    size: str


class _IndexTable(HTMLParser):
    """Document rows from EDGAR's Document Format Files table."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[tuple[str, str | None]]] = []
        self._row: list[tuple[str, str | None]] | None = None
        self._parts: list[str] | None = None
        self._href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._parts, self._href = [], None
        elif tag == "a" and self._parts is not None:
            self._href = dict(attrs).get("href")

    def handle_data(self, data: str) -> None:
        if self._parts is not None:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._row is not None and self._parts is not None:
            self._row.append(("".join(self._parts).strip(), self._href))
            self._parts, self._href = None, None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None


def _read_document(
    cik: str, accession: str, filename: str, settings: Settings, client: httpx.Client | None
) -> str:
    seen: list[int] = []
    raw = edgar_raw.filing_document_head(
        cik,
        accession,
        filename,
        max_bytes=MAX_DOCUMENT_BYTES,
        on_status=seen.append,
        settings=settings,
        client=client,
    )
    if not seen or not 200 <= seen[-1] < 300:
        code = seen[-1] if seen else 0
        raise ResearchToolError(f"EDGAR document request answered HTTP {code}", code)
    return t.html_to_text(raw.decode("utf-8", errors="replace"))


def _filing_documents(
    cik: str, accession: str, settings: Settings, client: httpx.Client | None
) -> list[_FilingDocument]:
    """Read the same accession's index; accept only filenames listed by index.json."""
    names = edgar_raw.filing_index(cik, accession, settings=settings, client=client)
    index_name = next(
        (
            name
            for name in names
            if name.lower() in (f"{accession}-index.htm", f"{accession}-index.html")
        ),
        None,
    )
    if index_name is None:
        return []
    seen: list[int] = []
    raw = edgar_raw.filing_document_head(
        cik,
        accession,
        index_name,
        max_bytes=MAX_DOCUMENT_BYTES,
        on_status=seen.append,
        settings=settings,
        client=client,
    )
    if not seen or not 200 <= seen[-1] < 300:
        code = seen[-1] if seen else 0
        raise ResearchToolError(f"EDGAR filing index answered HTTP {code}", code)
    table = _IndexTable()
    table.feed(raw.decode("utf-8", errors="replace"))
    table.close()
    allowed = set(names)
    folder = f"/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
    documents: list[_FilingDocument] = []
    for cells in table.rows:
        if len(cells) < 5 or cells[0][0].lower() in ("seq", "sequence"):
            continue
        description, filename, kind, size = (cells[i][0] for i in (1, 2, 3, 4))
        filename = _IXBRL_BADGE.sub("", filename)
        href = cells[2][1]
        if not filename or href is None:
            continue
        parsed = urlsplit(href)
        viewer = (
            not parsed.scheme
            and not parsed.netloc
            and parsed.path == "/ix"
            and not parsed.fragment
            and parsed.query in (f"doc={folder}{filename}", f"doc={folder}{filename}&xbrl=true")
        )
        safe_href = viewer or (
            not parsed.query
            and not parsed.fragment
            and (
                (not parsed.scheme and not parsed.netloc and parsed.path == filename)
                or (
                    parsed.scheme == "https"
                    and parsed.netloc == "www.sec.gov"
                    and parsed.path == folder + filename
                )
                or (not parsed.scheme and not parsed.netloc and parsed.path == folder + filename)
            )
        )
        if not safe_href or filename not in allowed:
            raise ResearchToolError(f"unsafe filing index link for {t.field(filename, 100)}")
        documents.append(_FilingDocument(description, filename, kind, size))
        if len(documents) >= _MAX_INDEX_ROWS:
            break
    return documents


def filings(
    settings: Settings,
    ticker: str,
    forms: str = ",".join(DEFAULT_FORMS),
    limit: int = 10,
    *,
    client: httpx.Client | None = None,
) -> ToolResult:
    """Recent EDGAR filings of `ticker`: form, filed, accepted, accession, 8-K items, URL."""
    ticker, limit = _ticker(ticker), _limit(limit)
    wanted = {f.strip().upper() for f in forms.split(",") if f.strip()}
    if not wanted or not all(_FORM.fullmatch(f) for f in wanted):
        raise ResearchToolError("--form must be a comma list of form types, e.g. 10-K,10-Q")
    cik = _cik(ticker, settings, client)
    rows = [r for r in _recent(cik, settings, client) if r["form"].upper() in wanted][:limit]
    data = [
        {
            "form": t.field(r["form"], 20),
            "filed": t.field(r["filingDate"], 12),
            "accepted": t.field(r["acceptanceDateTime"], 30),
            "accession": r["accessionNumber"],
            "url": _doc_url(cik, r),
            **({"items": t.field(r["items"], 60)} if "items" in r else {}),
        }
        for r in rows
    ]
    lines = [f"{ticker} (CIK {cik}): {len(data)} filing(s), newest first"] + [
        f"{d['form']}  filed {d['filed']}  accepted {d['accepted']}  {d['accession']}  {d['url']}"
        + (f"  items {d['items']}" if d.get("items") else "")
        for d in data
    ]
    return ToolResult({"ticker": ticker, "cik": cik, "filings": data}, lines)


def filing(
    settings: Settings,
    accession: str,
    ticker: str | None = None,
    section: str = "all",
    max_chars: int = DEFAULT_FILING_CHARS,
    exhibit: str | None = None,
    *,
    client: httpx.Client | None = None,
) -> ToolResult:
    """One filing's primary document or indexed exhibit as bounded plain text.

    The issuer is found from `ticker`, else from the accession's filer prefix; the
    primary document is read from that issuer's recent submissions, never from input.
    """
    try:
        edgar_raw.validate_accession(accession)
    except edgar_raw.InvalidFilingReferenceError as exc:
        raise ResearchToolError(str(exc)) from None
    if section not in t.SECTION_NAMES:
        raise ResearchToolError(f"--section must be one of {', '.join(t.SECTION_NAMES)}")
    if not 1 <= max_chars <= MAX_FILING_CHARS:
        raise ResearchToolError(f"--max-chars must be 1 to {MAX_FILING_CHARS}")
    if exhibit is not None and exhibit != "list" and not _EXHIBIT.fullmatch(exhibit):
        raise ResearchToolError("--exhibit must be list or a 99.x number, e.g. 99.1")
    if exhibit is not None and section != "all":
        raise ResearchToolError("--exhibit cannot be combined with --section")
    cik = _cik(_ticker(ticker), settings, client) if ticker else str(int(accession[:10]))
    row = _find_filing(cik, accession, settings, client)
    if row is None:
        raise ResearchToolError(
            f"{accession} is not among CIK {cik}'s recent filings or newest {MAX_OLDER_PAGES} "
            "older pages; pass --ticker of the issuer if it was filed by an agent"
        )
    documents: list[_FilingDocument] = []
    if exhibit:
        try:
            documents = _filing_documents(cik, accession, settings, client)
        except ValueError as error:
            raise ResearchToolError(
                f"filing index unreadable: {t.field(str(error), 100)}"
            ) from error
    elif section == "8k":
        try:  # the exhibit hint is optional: a failed index never fails the 8-K read
            documents = _filing_documents(cik, accession, settings, client)
        except (ResearchToolError, ValueError, httpx.HTTPError):
            documents = []
    accepted = t.field(row["acceptanceDateTime"], 30)
    if exhibit == "list":
        lines = [f"{row['form']} {accession} filed {row['filingDate']} accepted {accepted}"]
        lines += [
            f"{t.field(doc.kind, 30)}  {t.field(doc.description, FIELD_CHARS)}  "
            f"{t.field(doc.size, 20)} bytes"
            for doc in documents
        ]
        data: dict[str, Any] = {
            "accession": accession,
            "accepted": accepted,
            "documents": [
                {
                    "type": t.field(doc.kind, 30),
                    "description": t.field(doc.description, FIELD_CHARS),
                    "size": t.field(doc.size, 20),
                }
                for doc in documents
            ],
        }
        return ToolResult(data, lines)
    filename = row["primaryDocument"]
    exhibit_type: str | None = None
    if exhibit is not None:
        exhibit_type = f"EX-{exhibit.upper()}"
        match = next((doc for doc in documents if doc.kind.upper() == exhibit_type), None)
        if match is None:
            raise ResearchToolError(f"exhibit {exhibit_type} is not in filing {accession}'s index")
        filename = match.filename
    document = _read_document(cik, accession, filename, settings, client)
    body = document
    if section != "all" and exhibit is None:
        found = t.extract_section(document, section)
        if found is None:
            raise ResearchToolError(f"section {section} not found; try --section all")
        body = found
    text, truncated = t.bound(body, max_chars)
    selection = f"exhibit {exhibit_type}" if exhibit_type else f"section {section}"
    head = (
        f"{row['form']} {accession} filed {row['filingDate']} accepted {accepted} "
        f"({len(body)} chars, {selection})"
    )
    data = {
        "accession": accession,
        "form": row["form"],
        "filed": row["filingDate"],
        "accepted": accepted,
        "section": section,
        "exhibit": exhibit_type,
        "truncated": truncated,
        "text": text,
    }
    lines = [head, "", text]
    if section == "8k":
        exhibits = sorted(
            {doc.kind.upper() for doc in documents if _EXHIBIT_TYPE.fullmatch(doc.kind)}
        )
        if exhibits:
            lines.append(f"exhibits: {', '.join(exhibits)}; read with --exhibit 99.x")
            data["exhibits"] = exhibits
    return ToolResult(data, lines)


def search(
    settings: Settings,
    query: str,
    ticker: str | None = None,
    since: str | None = None,
    limit: int = 10,
    *,
    client: httpx.Client | None = None,
) -> ToolResult:
    """EDGAR full-text search hits (form, filed, company, accession, document); no snippets."""
    query = t.clean(query)
    if not query or len(query) > _QUERY_MAX:
        raise ResearchToolError(f"--query must be 1 to {_QUERY_MAX} characters")
    limit = _limit(limit)
    start = _date(since, "--since")
    cik = _cik(_ticker(ticker), settings, client) if ticker else None
    status, payload = edgar_raw.full_text_search(
        query,
        cik=cik,
        start=start.isoformat() if start else None,
        end=datetime.now(UTC).date().isoformat() if start else None,
        settings=settings,
        client=client,
    )
    if status != 200:
        raise ResearchToolError(f"EDGAR full-text search answered HTTP {status}", status)
    hits = (payload or {}).get("hits", {}).get("hits", [])[:limit]
    data = []
    for h in hits:
        src = h.get("_source", {})
        doc = str(h.get("_id", ":")).split(":", 1)[-1]
        highlight = h.get("highlight") or {}
        snippet = t.field(
            " ... ".join(str(x) for v in highlight.values() for x in v), SNIPPET_CHARS
        )
        data.append(
            {
                "snippet": snippet,
                "form": t.field(src.get("form", ""), 20),
                "filed": t.field(src.get("file_date", ""), 12),
                "company": t.field(", ".join(map(str, src.get("display_names", []))), FIELD_CHARS),
                "accession": t.field(src.get("adsh", ""), 25),
                "document": t.field(doc, 120),
            }
        )
    lines = [f"{len(data)} hit(s) for {query!r}"]
    if not any(d["snippet"] for d in data):
        lines.append("note: these hits carry no text snippet; read one with `analyst filing`")
    for d in data:
        lines.append(
            f"{d['form']}  filed {d['filed']}  {d['company']}  {d['accession']}  {d['document']}"
        )
        if d["snippet"]:
            lines.append(f"  ...{d['snippet']}...")
    return ToolResult(
        {"query": query, "hits": data, "snippets": any(d["snippet"] for d in data)}, lines
    )


def news(
    settings: Settings,
    ticker: str,
    since: str | None = None,
    limit: int = 10,
) -> ToolResult:
    """Alpaca news for `ticker`: headline, source, time, summary, URL (summary bounded)."""
    ticker, limit = _ticker(ticker), _limit(limit)
    start = _date(since, "--since")
    try:
        payload = alpaca_raw.news(
            ticker,
            datetime(start.year, start.month, start.day, tzinfo=UTC) if start else None,
            limit,
            settings=settings,
        )
    except alpaca_raw.AlpacaCredentialsError:
        raise
    except Exception as exc:  # the SDK raises its own APIError, requests errors, ...
        raise ResearchToolError(
            f"Alpaca news request failed ({type(exc).__name__}, HTTP {_sdk_status(exc)}); "
            "news on the data keys is unverified",
            _sdk_status(exc),
        ) from None
    items = payload.get("news", [])[:limit]
    data = [
        {
            "headline": t.field(i.get("headline", ""), FIELD_CHARS),
            "source": t.field(i.get("source", ""), 60),
            "time": t.field(i.get("created_at", ""), 40),
            "summary": t.field(i.get("summary", ""), SUMMARY_CHARS),
            "url": t.field(i.get("url", ""), 300),
        }
        for i in items
    ]
    lines = [f"{ticker}: {len(data)} news item(s), newest first"]
    for d in data:
        lines += [
            f"- {d['time']} [{d['source']}] {d['headline']}",
            f"  {d['summary']}",
            f"  {d['url']}",
        ]
    return ToolResult({"ticker": ticker, "news": data}, lines)


def quote(settings: Settings, ticker: str) -> ToolResult:
    """Latest daily bar and, when available, the latest IEX trade."""
    ticker = _ticker(ticker)
    today = datetime.now(UTC).date()
    try:
        fetched: dict[str, Any] = alpaca_raw.daily_bars(
            [ticker], today - timedelta(days=10), today, settings=settings
        )
        bars: list[dict[str, Any]] = fetched["bars"].get(ticker, [])
    except alpaca_raw.AlpacaCredentialsError:
        raise
    except Exception as exc:
        raise ResearchToolError(
            f"Alpaca bars request failed ({type(exc).__name__}, HTTP {_sdk_status(exc)})",
            _sdk_status(exc),
        ) from None
    if not bars:
        raise ResearchToolError(f"no recent daily bar for {ticker}")
    bar = bars[-1]
    trade: dict[str, Any] | None = None
    try:
        raw = alpaca_raw.latest_trade(ticker, settings=settings).get(ticker)
        if raw:
            trade = {
                "price": raw.get("p"),
                "size": raw.get("s"),
                "time": t.field(raw.get("t", ""), 40),
            }
    except alpaca_raw.AlpacaCredentialsError:
        raise
    except Exception:  # the trade is a nicety; the bar is the answer
        trade = None
    data: dict[str, Any] = {
        "ticker": ticker,
        "bar": {k: bar.get(k) for k in ("t", "o", "h", "l", "c", "v")},
        "trade": trade,
    }
    lines = [
        f"{ticker} daily bar {bar.get('t')}: open {bar.get('o')} high {bar.get('h')} "
        f"low {bar.get('l')} close {bar.get('c')} volume {bar.get('v')} (unadjusted)",
        f"latest trade: {trade}" if trade else "latest trade: unavailable",
    ]
    return ToolResult(data, lines)


def series(
    settings: Settings,
    series_id: str,
    since: str | None = None,
) -> ToolResult:
    """A FRED series' current observations since `since` (default: the last 90 days)."""
    if not _SERIES.fullmatch(series_id):
        raise ResearchToolError("--id must be a FRED series id such as DTB3")
    today = datetime.now(UTC).date()
    start = _date(since, "--since") or today - timedelta(days=90)
    try:
        payload = fred_raw.observations(series_id.upper(), today, start, settings=settings)
    except fred_raw.FredCredentialsError:
        raise
    except Exception as exc:
        raise ResearchToolError(
            f"FRED request failed ({type(exc).__name__}: {str(exc)[:120]})", _sdk_status(exc)
        ) from None
    rows = [
        {"date": t.field(o.get("date", ""), 12), "value": t.field(o.get("value", ""), 30)}
        for o in payload["observations"][-MAX_SERIES_ROWS:]
    ]
    data = {"series": series_id.upper(), "since": start.isoformat(), "observations": rows}
    lines = [f"{series_id.upper()} since {start}: {len(rows)} observation(s)"] + [
        f"{r['date']} {r['value']}" for r in rows
    ]
    return ToolResult(data, lines)
