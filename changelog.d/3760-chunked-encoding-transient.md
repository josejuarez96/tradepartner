- fix(adapters): treat ChunkedEncodingError as transient
### Fixed
- Treat requests.exceptions.ChunkedEncodingError on the name-change and merger fetches as transient (#3760)
