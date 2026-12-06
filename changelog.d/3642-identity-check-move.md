- identity_check moves out of store/ to health_identity_check (#3642, PR #4196): store no longer imports repair except raw_rederive; first layering slice.
### Changed
- identity_check moved from store/ to health_identity_check.py so store/ no longer imports repair (#3642); its one query now lives in store/asof.py
