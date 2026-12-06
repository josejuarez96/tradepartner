"""The exchange-transfer information in three real 2026 Form 8-A layouts."""

from datetime import date

from tradepartner.adapters.edgar import parse_8a_exchange_transfer


def test_gm_nasdaq_transfer_next_session() -> None:
    html = """<p>Securities to be registered pursuant to Section 12(b) of the Act:</p>
    <table><tr><td>Title of each class to be so registered</td><td>Name of each exchange</td></tr>
    <tr><td>Common Stock, $0.01 par value</td><td>The Nasdaq Stock Market LLC</td></tr></table>
    <p>If this form relates to the registration of a class of securities...</p>
    <p>General Motors Company is filing this Form 8-A in connection with the transfer of
    the listing of its common stock to Nasdaq from the NYSE.</p>"""
    assert parse_8a_exchange_transfer(
        html,
        old_class="Common Stock, $0.01 par value",
        old_exchange="NYSE",
        accepted_day=date(2026, 11, 16),
    ) == ("NASDAQ", date(2026, 11, 17))


def test_hlt_explicit_nasdaq_start() -> None:
    html = """<p>Securities to be registered pursuant to Section 12(b) of the Act:</p>
    <table><tr><td>Common Stock, $0.01 par value per share</td>
    <td>The Nasdaq Stock Market LLC</td></tr></table>
    <p>If this form relates to the registration of a class of securities...</p>
    <p>Hilton is filing in connection with the transfer of the listing from NYSE to Nasdaq.
    Trading will begin on Nasdaq at market open on November 5, 2026.</p>"""
    assert parse_8a_exchange_transfer(
        html,
        old_class="Common Stock",
        old_exchange="NYSE",
        accepted_day=date(2026, 11, 4),
    ) == ("NASDAQ", date(2026, 11, 5))


def test_cfr_common_and_preferred_share_txse_start() -> None:
    html = """<p>Securities to be registered pursuant to Section 12(b) of the Act:</p>
    <table><tr><td>Common Stock, par value $0.01 per share</td>
    <td>The Texas Stock Exchange</td></tr>
    <tr><td>Depositary Shares, each representing a 1/40th interest in Preferred Stock</td>
    <td>The Texas Stock Exchange</td></tr></table>
    <p>If this form relates to the registration of a class of securities...</p>
    <p>Cullen/Frost is filing in connection with the transfer of the listing from NYSE
    to TXSE. Trading will begin on TXSE at market open on November 12, 2026.</p>"""
    for title in ("Common Stock", "Depositary Shares"):
        assert parse_8a_exchange_transfer(
            html, old_class=title, old_exchange="NYSE", accepted_day=date(2026, 11, 9)
        ) == ("TXSE", date(2026, 11, 12))


def test_notes_filing_does_not_transfer_common() -> None:
    html = """<p>Securities to be registered pursuant to Section 12(b) of the Act:</p>
    <table><tr><td>Common Stock</td><td>The Nasdaq Stock Market LLC</td></tr></table>
    <p>If this form relates to the registration of a class of securities...</p>
    <p>The issuer announces a transfer of the listing from NYSE to Nasdaq.</p>"""
    assert (
        parse_8a_exchange_transfer(
            html,
            old_class="2.375% Notes due 2028",
            old_exchange="NYSE",
            accepted_day=date(2026, 11, 16),
        )
        is None
    )


def test_sun_txse_registration_without_transfer_wording() -> None:
    # Sunoco LP's 8-A12B of 2026-09-28, filed with its NYSE Form 25: the 12(b)
    # table names the class and the Texas Stock Exchange, and nothing else.
    html = """<p>Securities to be registered pursuant to Section 12(b) of the Act:</p>
    <p>Title of each class to be so registered Name of each exchange on which each class
    is to be registered Common Units Representing Limited Partner Interests Texas Stock
    Exchange</p><p>If this form relates to the registration of a class of securities</p>"""
    assert parse_8a_exchange_transfer(
        html,
        old_class="Common Units Representing Limited Partner Interests",
        old_exchange="NYSE",
        accepted_day=date(2026, 9, 28),
    ) == ("TXSE", date(2026, 9, 29))
    # The same registration on the Form 25's own exchange is no transfer.
    assert (
        parse_8a_exchange_transfer(
            html.replace("Texas Stock\n    Exchange", "New York Stock Exchange"),
            old_class="Common Units Representing Limited Partner Interests",
            old_exchange="NYSE",
            accepted_day=date(2026, 9, 28),
        )
        is None
    )
