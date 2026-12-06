- #3627 (PR #4207): one broker contract suite (10 cases) runs on FakeBroker and AlpacaBroker over the recorded paper payloads; tests only.
### Added
- A broker contract suite (`tests/adapters/test_broker_contract.py`) runs ten `Broker` ABC cases on both `FakeBroker` and `AlpacaBroker` (recorded payloads, no network) so the fake cannot drift from the adapter (#3627).
