# flakylab (sample repo with flaky tests)

Each test file has one known problem, so `testeng flaky samples/flakylab` has something to find:

| Test | Problem | Expected verdict |
|---|---|---|
| `test_cache.py::test_lookup_missing_key` | passes alone, fails after `test_remember_stores_value` (module-level cache) | order-dependent, polluter found |
| `test_tags.py::test_unique_tags_keeps_order` | `set()` iteration order changes with the hash seed | hash-order dependent |
| `test_ids.py::test_winner_is_not_last` | unseeded `random.choice` | randomness |
| `test_clock.py::test_greeting_is_known` | reads the real clock but always passes | at risk (static) |
| `test_stable.py` | none | stable |
