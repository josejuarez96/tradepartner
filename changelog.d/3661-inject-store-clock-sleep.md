- test(store): the five lock-retry tests drive an injected clock and sleep, asserting the backoff, the deadline sum and zero sleeps on the at-once paths, instead of wall-clock bounds.
### Fixed
- The store lock-retry tests no longer depend on a wall-clock bound that a stalled CI worker could break: an injectable clock and sleep now assert the exact backoff sequence, that no sleep runs past the deadline, and that the at-once paths never sleep.
