- Fixed: SEC snapshot tickers lose surrounding quotes (quote-only rows skipped); health rule listing_ticker_characters counts malformed listing tickers (#3928)
### Fixed
- Listings no longer get tickers with literal quote characters from the SEC ticker snapshot; new integrity rule listing_ticker_characters counts any stored ticker outside [A-Z0-9.-] (#3928)
