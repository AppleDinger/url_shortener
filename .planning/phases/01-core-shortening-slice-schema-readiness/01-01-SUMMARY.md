---
phase: 01-core-shortening-slice-schema-readiness
plan: 01
subsystem: api
tags: [fastapi, pydantic-settings, structlog, asgi-middleware, pytest, ruff, fakeredis]

requires: []
provides:
  - "PEP 621 pyproject.toml (pip + uv compatible) and local Python 3.13 .venv with fakeredis[lua]"
  - "Typed Settings model (app/core/config.py) covering all Phase 1 env vars and TTL bounds"
  - "GET /healthz readiness endpoint probing PostgreSQL and Redis with timeout and drain handling"
  - "Structured JSON logging (structlog) with uvicorn.access disabled"
  - "Pure ASGI RequestContextMiddleware attaching X-Request-ID, X-Replica-ID, and request_completed logs"
  - "DomainError hierarchy (9 locked snake_case slugs + PK/short-code collision signals) and plain JSON error handlers"
affects: [01-02, 01-03, 01-04, phase-2, phase-3, phase-4]

actuals:
  tokens: 11456
  tasks: 3
  commits: 3
  plan_head_before: dda35f13329fcf5f66f3ad1515f20e3dd1175d41
  plan_head_after: e1da86bed0d528b65d2a83aaefc4bbe3b19575bb

tech-stack:
  added:
    - "fastapi==0.168.5"
    - "starlette==1.11.2"
    - "pydantic==2.14.4"
    - "pydantic-settings==2.16.4"
    - "uvicorn==0.58.0"
    - "asyncpg==0.32.0"
    - "redis==8.2.1"
    - "hiredis==3.5.0"
    - "structlog==26.1.0"
    - "pytest==9.2.0"
    - "pytest-asyncio==1.5.0"
    - "httpx==0.29.0"
    - "asgi-lifespan==2.1.0"
    - "fakeredis==2.42.0"
    - "lupa==2.9"
    - "ruff==0.17.8"
  patterns:
    - "create_app(settings, *, pg_probe, redis_probe) factory with redirect_slashes=False and zero import-time sockets"
    - "Pure ASGI middleware (RequestContextMiddleware) avoiding BaseHTTPMiddleware buffering overhead"
    - "Plain JSON error contract {\"error\", \"detail\", \"request_id\"} with application/json and no RateLimit-* headers"
    - "Strict X-Request-ID regex (\\A[A-Za-z0-9._-]{1,128}\\Z via fullmatch) preventing trailing-newline/CRLF injection"

key-files:
  created:
    - pyproject.toml
    - .env.example
    - .gitignore
    - app/core/config.py
    - app/core/logging.py
    - app/domain/exceptions.py
    - app/api/errors.py
    - app/api/middleware.py
    - app/api/routers/health.py
    - app/main.py
    - tests/conftest.py
    - tests/unit/test_health.py
    - tests/unit/test_middleware_and_logging.py
    - tests/unit/test_errors.py
  modified: []

key-decisions:
  - "Used \\A[A-Za-z0-9._-]{1,128}\\Z with fullmatch for X-Request-ID so Python regex $ cannot accept a trailing newline"
  - "Set cache_logger_on_first_use=False in structlog.configure so PrintLoggerFactory resolves sys.stdout dynamically across pytest capsys tests"
  - "Added .gitignore covering .venv/, Python bytecode/build caches, pytest/ruff caches, and .env to keep workspace clean"
  - "Stripped any RateLimit-* headers in _error_response and avoided echoing raw validation input values in RequestValidationError detail"
  - "Committed directly to main per project git.branching_strategy=none and orchestrator instructions"

patterns-established:
  - "Dependency injection via optional app.state probes (pg_probe, redis_probe) and Settings factories (tests.conftest.make_settings)"
  - "Plain JSON exception handler registration before catch-all routes in app/main.py"

requirements-completed:
  - OPSV-02
  - REDR-03

coverage:
  - id: D1
    description: "PEP 621 pyproject.toml installs cleanly into .venv via pip install -e .[dev] with working fakeredis[lua] Lua execution"
    verification:
      - kind: unit
        ref: ".venv\\Scripts\\python.exe -m pip install -e \".[dev]\" + fakeredis Lua INCRBY smoke check (lua_result=1000)"
        status: pass
    human_judgment: false
  - id: D2
    description: "GET /healthz returns 200 only when both PostgreSQL and Redis probes succeed and not draining, and 503 with zero secret leakage on failure/timeout/unconfigured/draining"
    requirement: OPSV-02
    verification:
      - kind: unit
        ref: "tests/unit/test_health.py"
        status: pass
    human_judgment: false
  - id: D3
    description: "Pure ASGI RequestContextMiddleware emits X-Request-ID, X-Replica-ID, and structured JSON request_completed logs with cache_status and latency_ms, and disables uvicorn.access"
    requirement: OPSV-02
    verification:
      - kind: unit
        ref: "tests/unit/test_middleware_and_logging.py"
        status: pass
    human_judgment: false
  - id: D4
    description: "All 4xx/5xx API errors return plain JSON {error, detail, request_id} with application/json, locked snake_case slugs, correlation headers, and no RateLimit-* headers"
    requirement: REDR-03
    verification:
      - kind: unit
        ref: "tests/unit/test_errors.py"
        status: pass
    human_judgment: false

duration: 6min
completed: 2026-12-25
status: complete
---

# Phase 01 Plan 01: Core Scaffolding, Readiness, Logging & Error Contract Summary

**PEP 621 FastAPI scaffold with Python 3.13 `.venv` (`fakeredis[lua]` verified), `GET /healthz` dependency probe, pure ASGI `structlog` JSON request-context middleware, and plain JSON `{error, detail, request_id}` error handling across all 9 locked error slugs.**

## Performance

- **Duration:** ~6 min
- **Started:** 2026-12-25T18:47:29Z
- **Completed:** 2026-12-25T18:53:40Z
- **Tasks:** 3
- **Files created:** 21 (including empty `__init__.py` package markers and `.gitignore`)

## Accomplishments
- Created PEP 621 `pyproject.toml`, `.env.example`, `.gitignore`, and Python 3.13 `.venv` via `pip install -e ".[dev]"`; verified `lupa==2.9` + `fakeredis==2.42.0` executes Lua `INCRBY` cleanly (`lua_result=1000`).
- Implemented `Settings` (`pydantic-settings`) enforcing `MAX_TTL_SECONDS=157680000`, `MIN_TTL_SECONDS=60` (commented override to `1` for Compose/tests), `BASE_URL` scheme/host/no-query/no-fragment/trailing-slash normalization, and pool/TTL bounds.
- Implemented `GET /healthz` probing PostgreSQL and Redis concurrently via `asyncio.gather` + `asyncio.wait_for`, returning `200` only when both succeed and not draining, and `503` without leaking DSN/credentials/exception text otherwise.
- Implemented `configure_logging()` (`structlog` JSON output to stdout, `uvicorn.access` disabled) and pure ASGI `RequestContextMiddleware` (strict `X-Request-ID` validation, duplicate header overwrite for `X-Request-ID`/`X-Replica-ID`, `request_completed` JSON access log with `cache_status` and `latency_ms`).
- Implemented `DomainError` subclasses covering all 9 locked snake_case slugs plus internal `PrimaryKeyCollisionError`/`ShortCodeCollisionError`, and wired plain JSON exception handlers covering `DomainError`, `RequestValidationError`, `StarletteHTTPException`, and unhandled `Exception` (`500`).

## Task Commits

Each task was committed atomically on `main` (per `git.branching_strategy: "none"`):

1. **Task 1: Scaffold PEP 621 package, config, .venv, and end-to-end GET /healthz tracer** - `d8d7489` (feat)
2. **Task 2: Add structlog JSON logging and pure ASGI request-context middleware** - `3c52395` (feat)
3. **Task 3: Add domain exceptions and plain JSON error handlers** - `e1da86b` (feat)

## Installed Key Package Versions

- Runtime: `fastapi==0.168.5`, `starlette==1.11.2`, `pydantic==2.14.4`, `pydantic-core==2.50.5`, `pydantic-settings==2.16.4`, `uvicorn==0.58.0`, `httptools==0.9.0`, `asyncpg==0.32.0`, `redis==8.2.1`, `hiredis==3.5.0`, `structlog==26.1.0`, `python-dotenv==1.2.4`
- Dev: `pytest==9.2.0`, `pytest-asyncio==1.5.0`, `httpx==0.29.0`, `asgi-lifespan==2.1.0`, `fakeredis==2.42.0`, `lupa==2.9`, `ruff==0.17.8`

## Verification Results

- `.venv\Scripts\pytest.exe tests/unit/test_health.py -q` -> `9 passed in 0.70s` (Task 1 tracer gate)
- `fakeredis[lua]` Lua smoke check -> `lua_result=1000`
- `.venv\Scripts\pytest.exe tests/unit/test_health.py tests/unit/test_middleware_and_logging.py -q` -> `22 passed in 0.81s` (Task 2)
- `.venv\Scripts\pytest.exe tests/unit -q` -> `37 passed in 0.93s` (Task 3 final)
- `.venv\Scripts\ruff.exe check app tests` -> `All checks passed!`
- `.venv\Scripts\ruff.exe format --check app tests` -> `18 files already formatted`
- Root `Long` file verified untouched (`0` bytes, original timestamp `25-12-2026 22:14:54`).

## Files Created/Modified
- `pyproject.toml` - PEP 621 package metadata, dependencies (`fakeredis[lua]`, `asgi-lifespan`), pytest marker config, ruff rules
- `.env.example` - Documented Phase 1 environment defaults
- `.gitignore` - Ignores `.venv/`, bytecode/build artifacts, test/lint caches, and `.env`
- `app/__init__.py`, `app/core/__init__.py`, `app/domain/__init__.py`, `app/api/__init__.py`, `app/api/routers/__init__.py` - Package markers
- `app/core/config.py` - `Settings` model and `get_settings()`
- `app/core/logging.py` - `configure_logging()` and `get_logger()` using `structlog`
- `app/domain/exceptions.py` - `DomainError` hierarchy (9 slugs) and collision signals
- `app/api/errors.py` - Plain JSON exception handlers and `register_exception_handlers()`
- `app/api/middleware.py` - Pure ASGI `RequestContextMiddleware`
- `app/api/routers/health.py` - `GET /healthz` readiness probe endpoint
- `app/main.py` - `create_app()` factory and module-level `app`
- `tests/__init__.py`, `tests/unit/__init__.py`, `tests/conftest.py` - Test package markers and `make_settings()` fixture
- `tests/unit/test_health.py` - Readiness probe and `Settings` tests
- `tests/unit/test_middleware_and_logging.py` - Middleware correlation, log injection, JSON schema, and `uvicorn.access` tests
- `tests/unit/test_errors.py` - Domain error mapping, validation error redaction, HTTP exception, 500 correlation header, and collision exception tests

## Decisions Made
- Tightened `SAFE_REQUEST_ID_RE` from `^...$` to `\A[A-Za-z0-9._-]{1,128}\Z` with `fullmatch()` so Python's `$` cannot accept a trailing `\n` (T-01-01).
- Set `cache_logger_on_first_use=False` in `structlog.configure()` so `PrintLoggerFactory` resolves `sys.stdout` dynamically during `pytest` `capsys` capture.
- Added `db_pool_min_size <= db_pool_max_size` validation alongside `min_ttl_seconds <= max_ttl_seconds` and rejected query/fragment strings in `base_url`.
- Kept `ROADMAP.md` and `STATE.md` untouched per orchestrator instructions.

## Deviations from Plan

### Auto-fixed Issues

**1. [Rule 2 - Missing Critical / Hygiene] Added `.gitignore` for `.venv/` and caches**
- **Found during:** Task 1 (creating `.venv`)
- **Issue:** Repository had no `.gitignore`, leaving `.venv/`, `__pycache__/`, `*.egg-info/`, and `.pytest_cache/` untracked.
- **Fix:** Added `.gitignore` excluding virtualenvs, Python bytecode/build outputs, test/linter caches, and `.env`.
- **Files modified:** `.gitignore`
- **Verification:** `git status --short` hides `.venv/` and generated caches cleanly.
- **Committed in:** `d8d7489` (part of Task 1 commit)

**2. [Rule 2 - Security Hardening] Used `\A...\Z` with `fullmatch()` for `X-Request-ID` validation**
- **Found during:** Task 2 (`app/api/middleware.py`)
- **Issue:** In Python regex, `$` matches immediately before a trailing `\n`, which would let `"req\n"` pass T-01-01 header/log injection validation if matched with `.match()`.
- **Fix:** Used `re.compile(r"\A[A-Za-z0-9._-]{1,128}\Z")` with `.fullmatch()` and added explicit `\n` and `\r\n` test cases.
- **Files modified:** `app/api/middleware.py`, `tests/unit/test_middleware_and_logging.py`
- **Verification:** Both newline payloads rejected and replaced with `uuid4().hex`.
- **Committed in:** `3c52395` (part of Task 2 commit)

---

**Total deviations:** 2 auto-fixed (2 Rule 2 hygiene/security hardening)
**Impact on plan:** Necessary for repository hygiene and strict T-01-01 mitigation. No scope creep.

## Issues Encountered
- Sandbox blocked `pypi.org` DNS during initial `pip install -e ".[dev]"` and blocked `.git/index.lock` during `git commit`; escalated only those single commands outside sandbox as instructed.
- `ruff check` flagged one `E501` line (101 chars) in `tests/unit/test_middleware_and_logging.py`; wrapped and included in Task 3 commit `e1da86b`, after which all checks passed.

## User Setup Required
None - no external service configuration required.

## Known Stubs
None.

## Self-Check: PASSED
Verified all created files exist, commits `d8d7489`, `3c52395`, and `e1da86b` are ancestors of `HEAD`, `37` unit tests pass, `ruff check` and `ruff format --check` exit `0`, and `Long` remains untouched.

## Next Phase Readiness
- Ready for Phase 1 Plans `01-02`, `01-03`, and `01-04`: `.venv` is installed with `asyncpg`, `redis[hiredis]`, `fakeredis[lua]`, `pytest`, and `ruff`; `app/main.py`, `app/core/{config,logging}.py`, `app/domain/exceptions.py`, and `app/api/{errors,middleware}.py` provide the shared foundation.
- Supply-chain note (`T-01-SC`): all installed packages are sourced from `STACK.md`/PyPI and remain unpinned by hash in `pyproject.toml`; generate a hash-locked `uv.lock` once `uv` is available in Docker/CI.

---
*Phase: 01-core-shortening-slice-schema-readiness*
*Completed: 2026-12-25*
