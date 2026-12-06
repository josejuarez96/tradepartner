- Package layering ratchet: tests/test_layering.py scans imports against a layer map; 95 existing violations baselined (#3597).
### Added
- tests/test_layering.py and tests/layering_baseline.txt: new upward or same-layer cross-package imports fail; fixed edges force the baseline to shrink. (#3597)
