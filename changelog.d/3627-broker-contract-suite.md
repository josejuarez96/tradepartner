- Add broker contract suite running against FakeBroker and AlpacaBroker (10 cases x 2 brokers + both-brokers check)
### Added
- tests/adapters/broker_contract.py: harness protocol and FakeHarness/AlpacaHarness implementations
- tests/adapters/test_broker_contract.py: 10 contract cases + meta-test ensuring every case takes the harness fixture
