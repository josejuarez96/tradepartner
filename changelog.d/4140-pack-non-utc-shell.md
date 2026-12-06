- picks pack builds from a New York-time shell: the picks commands open the store pinned to UTC and borrow_status_as_of reads UTC itself ([#4160](https://github.com/josejuarez96/tradepartner/pull/4160))
### Fixed
- `picks pack` no longer crashes with a polars time-zone error when the shell is not UTC; picks commands open the store through `open_read_only` and `borrow_status_as_of` converts to UTC (#4140)
