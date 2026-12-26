# Testing

Sharpline has three independent test suites, all run on every push by
`.github/workflows/ci.yml`:

| Suite | Command | Scope |
|---|---|---|
| Backend — pytest | `cd backend && pytest tests/ --cov=app` | model engine, devig, recompute pipeline, REST + WebSocket API, admin API, Celery tasks, adapters, normalise |
| Frontend — vitest | `cd frontend && npx vitest run` | pure helpers (`suggestedBet`, `totalDirection`, `format`, `colors`, `api`) |
| Frontend — Playwright | `cd frontend && npx playwright test` | critical dashboard/admin flows with mocked API routes |

## Backend suite

The backend tests run against **in-memory SQLite** built from the real
SQLAlchemy metadata (`Base.metadata.create_all`), so routes and services are
exercised with real queries rather than mocks of the ORM. Two portability
shims in `app/models.py` make that work:

* `factors_json` is `JSONB` on Postgres and plain `JSON` on SQLite
  (`JSONB().with_variant(JSON(), "sqlite")`).
* BigInteger primary keys map to `Integer` on SQLite so they autoincrement.

No network calls are made: upstream adapters (The Odds API, Squiggle,
Wikipedia, nrl.com, ESPN, OpenWeatherMap) are stubbed at the `httpx` boundary
or replaced via `monkeypatch`; Redis and Celery sub-tasks are replaced with
in-process fakes.

Layout:

* `tests/test_model.py`, `test_normalise.py`, `test_quota.py`, `test_weather.py`,
  `test_lineups.py` — model maths, de-vig, quota governor, weather and
  lineup merging (existing unit tests).
* `tests/test_api_routes.py` — every REST route plus the WebSocket endpoint
  against a seeded SQLite fixture.
* `tests/test_recompute.py` — `recompute_event` end to end, including
  confidence factors, weather/lineup context and the Redis publish hook.
* `tests/test_tasks.py` — `poll_odds`, `poll_lineups`, `poll_weather`,
  `recompute_event_task` and `prune_odds_history` control flow.
* `tests/test_adapters_extra.py` — Odds API client, nrl.com lineup scraper,
  Wikipedia H2H / AFL roster scrapers, standings adapters, normalise helpers.
* `tests/test_admin_api.py` — admin lineup CRUD, bookmakers, params, teams,
  system status, demo seeder and events dropdown.

CI enforces a coverage floor (`--cov-fail-under`) so a drop fails the build.

## Running locally

```bash
# Backend
cd backend
python -m venv .venv && ./.venv/Scripts/python -m pip install -e ".[dev]"   # Windows
./.venv/Scripts/python -m pytest tests/ --cov=app --cov-report=term-missing

# Frontend
cd frontend
npm ci
npx vitest run
npx playwright test        # requires: npx playwright install chromium
npm run typecheck          # tsc --noEmit
```
