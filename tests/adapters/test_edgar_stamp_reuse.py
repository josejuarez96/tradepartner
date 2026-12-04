"""#3911: a (CIK, accession) pair with no cached stamp reuses the stamp another
CIK of the same batch already holds for that accession, instead of fetching
this CIK's submissions and SGML headers.

An acceptance time belongs to the accession: a Form 4 is listed in `form.idx`
under its issuer and every reporting owner, and each one's per-CIK path reads
the same `acceptanceDateTime` and the same SGML header. The T324 seed stamps
~33k owner CIKs a quarter from 2003Q3 that way. These tests drive
`EdgarFilingSource._stamp` over a fake transport whose unrouted URLs fail the
test, so a reuse that still fetched would fail here.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from edgar_transport import EdgarRouter, edgar_settings

from tradepartner.adapters.edgar import UnstampedFiling
from tradepartner.adapters.edgar_source import EdgarFilingSource, SubmissionRecord
from tradepartner.config import Settings

ISSUER, OWNER, OTHER = "0000320193", "0001214156", "0001214157"
ACCESSION = "0001214156-24-000001"
CLOCK = datetime(2024, 6, 1, 12, tzinfo=UTC)
_ET = ZoneInfo("America/New_York")
#: (label, form, filing date, payload stamp, SGML acceptance or None). The
#: pre-2001 case: EDGAR's header carries no acceptance, the payload's
#: midnight stamp is the only source, and it is cached unchecked.
CASES = (
    (
        "modern",
        "4",
        date(2024, 3, 5),
        "2024-03-05T21:09:08.000Z",
        datetime(2024, 3, 5, 21, 9, 8, tzinfo=UTC),
    ),
    (  # the API served the stamp 5 h late (#1494); the SGML check corrects it
        "sgml-corrected",
        "4",
        date(2024, 3, 5),
        "2024-03-06T02:09:08.000Z",
        datetime(2024, 3, 5, 21, 9, 8, tzinfo=UTC),
    ),
    ("pre-2001", "SC 13D", date(1999, 5, 3), "1999-05-03T00:00:00.000Z", None),
)


def _payload(cik: str, form: str, filed: date, stamp: str) -> dict[str, object]:
    return {
        "cik": cik,
        "name": f"Synthetic {cik}",
        "filings": {
            "recent": {
                "accessionNumber": [ACCESSION],
                "form": [form],
                "primaryDocument": ["doc.xml"],
                "isInlineXBRL": [0],
                "acceptanceDateTime": [stamp],
                "filingDate": [filed.isoformat()],
            }
        },
    }


def _header(form: str, at: datetime | None) -> str:
    stamp = f"<ACCEPTANCE-DATETIME>{at.astimezone(_ET):%Y%m%d%H%M%S}\n" if at is not None else ""
    return (
        f"<SEC-DOCUMENT>{ACCESSION}.txt : 20240305\n<SEC-HEADER>{ACCESSION}.hdr.sgml : 20240305\n"
        f"{stamp}ACCESSION NUMBER:\t\t{ACCESSION}\nCONFORMED SUBMISSION TYPE:\t{form}\n"
        "</SEC-HEADER>\n<DOCUMENT>\n"
    )


def _route(router: EdgarRouter, cik: str, case: tuple[object, ...], stamp: str = "") -> None:
    _, form, filed, payload_stamp, sgml = case
    assert isinstance(form, str) and isinstance(filed, date) and isinstance(payload_stamp, str)
    assert sgml is None or isinstance(sgml, datetime)
    router.add(
        f"https://data.sec.gov/submissions/CIK{cik}.json",
        _payload(cik, form, filed, stamp or payload_stamp),
    )
    router.add(
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
        f"{ACCESSION.replace('-', '')}/{ACCESSION}.txt",
        _header(form, sgml),
    )


def _kept(
    ciks: tuple[str, ...], form: str, filed: date
) -> dict[str, dict[str, tuple[UnstampedFiling, tuple[int, int]]]]:
    quarter = (filed.year, (filed.month - 1) // 3 + 1)
    return {
        cik: {ACCESSION: (UnstampedFiling(cik, f"Name {cik}", form, ACCESSION, filed), quarter)}
        for cik in ciks
    }


def _source(settings: Settings, router: EdgarRouter, clock: datetime = CLOCK) -> EdgarFilingSource:
    return EdgarFilingSource(
        settings, client=router.client(), clock=lambda: clock, event_forms=("4", "SC 13D")
    )


def _requested(router: EdgarRouter, cik: str) -> list[str]:
    return [u for u in router.urls if f"CIK{cik}" in u or f"/data/{int(cik)}/" in u]


def _settings(path: Path) -> Settings:
    return edgar_settings(path, stamp_sgml_check=True)


def _per_cik(tmp_path: Path, case: tuple[object, ...]) -> SubmissionRecord:
    """The OWNER's stamp from its own submissions and header, alone in a fresh cache."""
    _, form, filed, _, _ = case
    assert isinstance(form, str) and isinstance(filed, date)
    router = EdgarRouter()
    _route(router, OWNER, case)
    source = _source(_settings(tmp_path / "alone"), router)
    return source._stamp(_kept((OWNER,), form, filed))[OWNER][ACCESSION]


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_a_cached_stamp_is_reused_exactly_as_the_per_cik_path_stamps_it(
    tmp_path: Path, case: tuple[object, ...]
) -> None:
    _, form, filed, _, _ = case
    assert isinstance(form, str) and isinstance(filed, date)
    expected = _per_cik(tmp_path, case)
    settings = _settings(tmp_path / "shared")
    seed = EdgarRouter()
    _route(seed, ISSUER, case)
    _source(settings, seed)._stamp(_kept((ISSUER,), form, filed))  # the issuer's stamp, cached

    router = EdgarRouter()  # nothing routed for either CIK: any fetch fails the test
    source = _source(settings, router)
    stamps = source._stamp(_kept((ISSUER, OWNER), form, filed))

    assert stamps[OWNER][ACCESSION] == expected
    assert router.urls == []
    assert source.stamps_reused == 1
    # Written to the owner's own stamps file: the next run reads it from there
    # (the cache never keeps the filing date, for a fetched stamp either).
    again = _source(settings, EdgarRouter())._stamp(_kept((OWNER,), form, filed))
    assert again[OWNER][ACCESSION] == replace(expected, filing_date=None)


def test_a_stamp_fetched_earlier_in_the_batch_is_reused_by_a_later_cik(tmp_path: Path) -> None:
    case = CASES[0]
    expected = _per_cik(tmp_path, case)
    router = EdgarRouter()
    _route(router, ISSUER, case)  # the owner is not routed
    source = _source(_settings(tmp_path / "batch"), router)

    stamps = source._stamp(_kept((ISSUER, OWNER), "4", date(2024, 3, 5)))

    assert stamps[OWNER][ACCESSION] == expected
    assert _requested(router, OWNER) == []
    assert source.stamps_reused == 1


def test_conflicting_cached_stamps_fall_back_to_the_cik_s_own_fetch(tmp_path: Path) -> None:
    case = CASES[0]
    expected = _per_cik(tmp_path, case)
    settings = _settings(tmp_path / "conflict")
    seed = _source(settings, EdgarRouter())
    true_at = datetime(2024, 3, 5, 21, 9, 8, tzinfo=UTC)
    for cik, at in ((ISSUER, true_at), (OTHER, true_at.replace(hour=22))):
        seed._save_stamps(cik, {ACCESSION: SubmissionRecord(ACCESSION, "4", "doc.xml", False, at)})

    router = EdgarRouter()
    _route(router, OWNER, case)
    source = _source(settings, router)
    stamps = source._stamp(_kept((ISSUER, OTHER, OWNER), "4", date(2024, 3, 5)))

    assert stamps[OWNER][ACCESSION] == expected
    assert f"https://data.sec.gov/submissions/CIK{OWNER}.json" in router.urls
    assert source.stamps_reused == 0
    assert source.stamp_reuse_conflicts == 1


def test_an_unstampable_cached_record_is_never_reused(tmp_path: Path) -> None:
    case = CASES[0]
    expected = _per_cik(tmp_path, case)
    settings = _settings(tmp_path / "unstampable")
    seed = _source(settings, EdgarRouter())
    seed._save_stamps(ISSUER, {ACCESSION: SubmissionRecord(ACCESSION, "4", "", False, None)})

    router = EdgarRouter()
    _route(router, OWNER, case)
    source = _source(settings, router)
    stamps = source._stamp(_kept((ISSUER, OWNER), "4", date(2024, 3, 5)))

    assert stamps[OWNER][ACCESSION] == expected
    assert f"https://data.sec.gov/submissions/CIK{OWNER}.json" in router.urls
    assert source.stamps_reused == 0


def test_a_reused_clock_suspect_stamp_is_counted_as_the_per_cik_path_counts_it(
    tmp_path: Path,
) -> None:
    """A stamp two sessions after its filing date is clock-suspect (#1382); the
    event-clock check runs on a reused stamp exactly as on a fetched one."""
    case = ("suspect", "4", date(2024, 3, 5), "2024-03-08T15:00:00.000Z", None)
    alone = EdgarRouter()
    _route(alone, OWNER, case)
    per_cik = _source(_settings(tmp_path / "alone"), alone)
    per_cik._stamp(_kept((OWNER,), "4", date(2024, 3, 5)))
    assert per_cik.filing_events_clock_suspect == 1  # the baseline counts it

    settings = _settings(tmp_path / "shared")
    seed = EdgarRouter()
    _route(seed, ISSUER, case)
    _source(settings, seed)._stamp(_kept((ISSUER,), "4", date(2024, 3, 5)))
    source = _source(settings, EdgarRouter())
    source._stamp(_kept((ISSUER, OWNER), "4", date(2024, 3, 5)))

    assert source.stamps_reused == 1
    assert source.filing_events_clock_suspect == per_cik.filing_events_clock_suspect
    assert source.filing_events_clock_suspect_accessions == [ACCESSION]


@pytest.mark.parametrize(
    ("clock", "reason"),
    [
        (datetime(2024, 3, 5, 20, tzinfo=UTC), "not_yet_known"),
        (CLOCK, None),
    ],
)
def test_a_reused_stamp_passes_the_same_sec_forms_checks(
    tmp_path: Path, clock: datetime, reason: str | None
) -> None:
    """`_sec_stamped` (the SEC forms read of a cached stamp) treats a reused stamp
    as it treats the owner's own: refused while not yet known at the run clock."""
    case = CASES[0]
    results = []
    for label, reuse in (("alone", False), ("shared", True)):
        settings = edgar_settings(tmp_path / label, stamp_sgml_check=True).model_copy(deep=True)
        settings.events.sec_forms_enabled = True
        if reuse:
            seed = EdgarRouter()
            _route(seed, ISSUER, case)
            _source(settings, seed)._stamp(_kept((ISSUER,), "4", date(2024, 3, 5)))
            _source(settings, EdgarRouter())._stamp(_kept((ISSUER, OWNER), "4", date(2024, 3, 5)))
        else:
            router = EdgarRouter()
            _route(router, OWNER, case)
            _source(settings, router)._stamp(_kept((OWNER,), "4", date(2024, 3, 5)))
        reader = _source(settings, EdgarRouter(), clock)
        record = reader._sec_stamped(OWNER, ACCESSION, date(2024, 3, 5))
        results.append((record, dict(reader.sec_forms_counts)))
    assert results[0] == results[1]
    record, counts = results[1]
    if reason is None:
        assert record is not None
        assert record.accepted_at == datetime(2024, 3, 5, 21, 9, 8, tzinfo=UTC)
    else:
        assert record is None and counts.get(reason) == 1


def test_a_clock_suspect_reused_stamp_is_refused_by_the_sec_forms_read(tmp_path: Path) -> None:
    case = ("suspect", "4", date(2024, 3, 5), "2024-03-08T15:00:00.000Z", None)
    results = []
    for label, reuse in (("alone", False), ("shared", True)):
        settings = edgar_settings(tmp_path / label, stamp_sgml_check=True).model_copy(deep=True)
        settings.events.sec_forms_enabled = True
        if reuse:
            seed = EdgarRouter()
            _route(seed, ISSUER, case)
            _source(settings, seed)._stamp(_kept((ISSUER,), "4", date(2024, 3, 5)))
            _source(settings, EdgarRouter())._stamp(_kept((ISSUER, OWNER), "4", date(2024, 3, 5)))
        else:
            router = EdgarRouter()
            _route(router, OWNER, case)
            _source(settings, router)._stamp(_kept((OWNER,), "4", date(2024, 3, 5)))
        reader = _source(settings, EdgarRouter())
        results.append(
            (reader._sec_stamped(OWNER, ACCESSION, date(2024, 3, 5)), dict(reader.sec_forms_counts))
        )
    assert results[0] == results[1]
    assert results[1][0] is None and results[1][1].get("clock_suspect") == 1


def test_a_reused_record_with_unknown_items_leaves_the_file_unrefreshed(tmp_path: Path) -> None:
    """A donor from an old-layout or unrefreshed file has no `items`; the
    receiving file stays `items_refreshed: false`, so `filing_events` fills
    them from this CIK's own payload instead of treating them as final."""
    settings = _settings(tmp_path / "items")
    seed = _source(settings, EdgarRouter())
    at = datetime(2024, 3, 5, 21, 9, 8, tzinfo=UTC)
    record = SubmissionRecord(ACCESSION, "4", "doc.xml", False, at, None)
    seed._save_stamps(ISSUER, {ACCESSION: record}, items_refreshed=False)

    source = _source(settings, EdgarRouter())
    source._stamp(_kept((ISSUER, OWNER), "4", date(2024, 3, 5)))

    assert source.stamps_reused == 1
    stored = json.loads(
        next((Path(settings.edgar.cache_dir) / "stamps").glob(f"*/{OWNER}.json")).read_text()
    )
    assert stored["items_refreshed"] is False
    assert stored["records"][ACCESSION][4] is None
