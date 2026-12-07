# Website

## Testing

The smoke suite covers the full API surface end-to-end against an isolated,
self-contained backend — no running server, database setup, Modal credentials,
or email provider needed:

```bash
python tests/smoke_test.py
```

It bootstraps a throwaway copy of `backend/` with a fresh SQLite DB and stubbed
`modal`/`resend` clients (the GPU job protocol is exercised deterministically
offline), then runs ~50 checks across authentication, async jobs, rate limits,
tier management, error handling, and auth middleware. Exits 0 on success.

Requires the backend's Python dependencies (`requirements_prod.txt`, minus
`modal` and `uWSGI` — both are stubbed). Known gaps the suite documents are
listed in `ISSUES.md` section 8.