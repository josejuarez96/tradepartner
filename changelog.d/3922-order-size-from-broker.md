- A sent order logged before sizes existed now gets its size from the broker's own order record, so its shortfall can be measured (#3922).
### Fixed
- Reconcile stores the broker's recorded size for orders whose sent row has none; the journal waits for it, then measures the shortfall (#3922).
