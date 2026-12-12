# Implementation Plan: OIA tests that depend on order or on Redis leftovers (#737)

**Status:** Approved <!-- Draft | Pending Review | Approved | Rejected -->
**Date:** 2026-12-11
**Target Environment:** none: test-only; no deployed code changes

> Development on this story may not begin until Status = Approved.

> **How this plan was written.** The `zorven-implementation-plan` skill's
> template and reference files are still missing. This plan uses the same
> structure as the approved #733 and #734 plans.

## 1. Problem

There are three independent causes, each reproduced on 2026-12-11 against local Redis
(`localhost:6379/2`).

### 1.1 Watchdog: a fixed claim key that outlives a failed run

`test_stuck_session_watchdog_finalises` uses fixed ids (`tenant-1`,
`sess-stuck`). The watchdog claims a session with
`SET oia:v1:{tenant}:watchdog:{session} NX EX 120`
(`app/logic/watchdog.py`). The test deletes its keys only after every
assertion passes.

- Any earlier run that didn't clean up leaves that key in place: a failed run,
  a killed run, or a parallel suite on the same Redis. The next run within
  120 s then sees `closed == 0`. **Reproduced:** setting the key first
  gives exactly `assert 0 == 1`. That explains "fails on its own".
- The failure also leaves a stale `sess-stuck` session hash, which the other
  watchdog tests' sweeps will then close.

### 1.2 Shielded-write reporting: structlog caching after `app.main` is imported

- **Run alone:** `app.main` is never imported, so `configure_logging()` never
  runs. structlog keeps its defaults (`cache_logger_on_first_use=False`), and
  `capture_logs()` sees `ws.logger`.
- **After `tests/test_live_lock_release.py`:** its socket fixtures import
  `app.main`, which sets `cache_logger_on_first_use=True`. `ws.logger` then
  logs during the socket tests, outside any capture, and caches its JSON
  processor chain. Later `capture_logs()` blocks miss it.

Measured in the suite: after that file, a capture sees a newly created logger
but not `ws.logger`. A pairwise bisection of every earlier test file found
`test_live_lock_release.py` to be the only one that causes this. All 4 tests
fail after it and pass without it.

### 1.3 Outbox: `drain_all` drains every tenant

`OutboxWriter.drain_all` scans `oia:v1:*:outbox:backend`, so it drains
every tenant's outbox. `test_drain_replays_entries_fifo` cleans up only
its own tenant. Socket tests leave entries (with a 24 h TTL) whenever
`BackendClient` can't reach the Django stub. Local Redis had 45 such entries
across `t-1`, `live-c-…` and `long-c-…`. Any of them inflate the count
(`10 == 2`).

## 2. Scope

### 2.1 Watchdog

- Each test gets unique tenant and session ids (a uuid suffix).
- Each test deletes its session and claim keys in a `finally` block, so a
  failing run can't affect the next one.

### 2.2 Logging

Make test runs use `cache_logger_on_first_use=False` without changing
production:

- `configure_logging()` takes a `cache_loggers: bool = True` argument.
- `tests/conftest.py`, at import time and before any app module is
  imported, sets `OIA_LOG_CACHE=false`.
- `app.main` passes that setting through `Settings` (`app/core/config.py`),
  as the service's conventions require; no `os.environ` reads.
- Production keeps caching (default `True`), for performance.

The conftest change has to run before `app.main` is imported: once a logger
has cached its chain, reconfiguring won't uncache it.

*(Found during implementation: an import-time `setdefault` alone did nothing.
The autouse `_required_env` fixture deletes every `OIA_` variable before each
test and re-sets only `REQUIRED_ENV`, and `app.main` is first imported inside a
test. So `OIA_LOG_CACHE=false` is in `REQUIRED_ENV` as well. The import-time
default stays, for any module that imports `app.main` during collection.)*

### 2.3 Outbox

- The FIFO test checks the order and count of **its own tenant's** entries
  only.
- A fixture removes every `oia:v1:*:outbox:backend` key at the start of each
  outbox test, so other tests' leftovers can't interfere. All writers of
  those keys are in this test suite: the test Redis is `localhost:6379/2`,
  and the running `oia` container uses compose Redis, as #737 notes.
- **D-2** covers whether to also stop the socket tests from leaving entries.

*(Changed after code review of #745: A-1 was false. Compose publishes Redis
on host port 6379 and the `oia` container uses DB 2 of it, so on a machine
without a native Redis the global wipe would delete a live container's
buffered backend writes. The wipe now deletes only this file's own tenants,
and every drain goes through `own_only`, which refuses other tenants'
entries so they are put back untouched. `pending_count` is checked as a
change from its starting value. The watchdog's sweep still covers all of
DB 2. Scoping it needs a production change, so it is left to #744.)*

### What this does not deliver

- The 8 local failures that come from spaCy not being installed
  (`redact_pii`, `test_tenant_isolation_blocks_foreign_uuid`). Known; they
  pass in CI.
- Removing `AsyncMock` from `test_watchdog.py` (see D-3).

## 3. Assumptions

1. **A-1** Nothing outside the OIA test suite writes
   `oia:v1:*:outbox:backend` keys to the test Redis (`localhost:6379/2`).
   If that's wrong, the cleanup fixture in 2.3 would delete their data, so
   2.3 falls back to tenant-scoped assertions only.
2. **A-2** Turning off structlog's logger cache in tests changes no
   assertion other than these 4. To be confirmed with a full-suite run.

## 4. Decisions needing your call

- **D-1 Logging fix: a config setting rather than a conftest-only patch.**
  *Recommended: the setting.* Re-running `structlog.configure()` in
  `conftest.py` would also work, but only for as long as conftest runs before
  any app import. A setting makes the dependency explicit and testable.
- **D-2 Stop the socket tests leaving outbox entries.** *Recommended: not
  in this PR.* Doing so would change the shared handshake fixtures that
  several suites use, and 2.3 already isolates the outbox tests.
- **D-3 `AsyncMock` in `test_watchdog.py`.** *Recommended: a separate
  issue.* The backend and event emitter are mocked there, against the
  no-mocks rule. Replacing them with the real local Django stub and emitter
  is real work, unrelated to the flakiness.

## 5. Testing

### 5.1 Unit

The fixed tests themselves. Each is run alone, then in full-suite order, then
**3 times in a row**.

### 5.2 Property

Not applicable.

### 5.3 Integration (the actual check)

- **Watchdog:** set `oia:v1:<id>:watchdog:<id>` first, as in 1.1. The test
  still passes, because its ids are unique.
- **Logging:** `pytest tests/test_live_lock_release.py
  tests/test_shielded_write_reporting.py` fails today (4 failed) and must
  pass after the fix.
- **Outbox:** seed 10 entries under another tenant, then run the FIFO test.
  It must pass.
- Full OIA suite: the only failures left are the 8 known spaCy ones.

### 5.4 E2E

Not applicable.

## 6. GCP cost

None.

## 7. Git workflow

Branch `fix/737-oia-test-isolation` from `development_main`, PR into
`development_main`, `Closes #737`. Service `black>=24`, `flake8`, `mypy`.
