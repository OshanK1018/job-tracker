# Contributing

## Classification cache

`LOGIC_VERSION` in `job_tracker/constants.py` is part of the sqlite cache key.

Bump it in the same change whenever classification behavior changes:

- sender or subject rules in `job_tracker/rules.py`
- body-status phrases or routing
- the classifier prompt in `job_tracker/classifier.py`

Leaving the version unchanged makes the next run reuse old statuses. `tests/test_logic_version.py` hashes `rules.py`. When that test fails, bump `LOGIC_VERSION` and update the expected hash in the test.
