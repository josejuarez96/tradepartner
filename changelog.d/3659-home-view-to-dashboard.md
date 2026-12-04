- dashboard home_view moved out of execution; execution no longer imports the dashboard; the moved file stays on the safety-review path ([#3727](https://github.com/josejuarez96/tradepartner/pull/3727))
### Changed
- `execution/home_view.py` moves to `dashboard/home_view.py` unchanged; a boundary test holds that `execution` never imports the dashboard, and the file stays on the safety-review path (#3659)
