# Submission note

- **#4127 — Follow-up timezone:** Naive wall times use the tenant timezone and storage uses naive UTC; offset-aware inputs are normalized to UTC, and stored values are rendered in the tenant timezone. Previously stored local-time rows are not migrated. Ambiguous/nonexistent daylight-saving wall times remain unvalidated.
- **#4131 — Search:** Search uses parameterized literal substring matching. Apostrophe and injection-shaped query tests pass. The supplied SQLAlchemy expression was parameterized, so an SQL injection vulnerability was not reproduced.
- **#4140 — Pagination:** Added an exclusive `before_id` cursor and `X-Next-Before-Id` response header. Following the cursor avoids repeats when new leads are inserted between requests. Offset-only pagination can still shift during concurrent inserts.
- **Messages and claims:** Message retries with a stable `Idempotency-Key` use a database-backed SQLite conflict insert; key reuse with different content returns 409. Lead claiming retains its conditional owner-is-null update. Both race tests release separate `TestClient` requests together at an ASGI barrier.

## Validation

Ran pytest from this exact submission directory using the configured project Python environment: `python -m pytest -q` — **11 passed**. Repeated the full suite three additional times; each run reported **11 passed**. The earlier `stage2_starter_fixed.zip` was stale and contained only 6 tests; this archive was rebuilt to include the current 11 tests. Concurrency checks are in-process SQLite/TestClient tests only, not production multi-process or load tests.

## Known limitations

Message deduplication requires callers to send the same stable idempotency key on retries. Legacy page-number clients must adopt the response cursor to avoid duplicates during concurrent inserts. SQLite lock contention and DST ambiguous/nonexistent local times are not otherwise addressed. The tests do not establish multi-process concurrency guarantees. No production-data migration was performed.
