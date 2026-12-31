# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

LeadGen is a Python 3.14 service (FastAPI API + Taskiq workers) that discovers companies (Tavily search + LLM agents), qualifies them, indexes qualified leads into Qdrant, and optionally finds contacts via Hunter.io (off by default). `frontend/` is a separate single-operator Next.js console that fronts the API.

## Commands

Backend (uv, from repo root):
- `uv sync` — install deps
- `uv run pytest tests/unit` — fast tests, no infrastructure
- `uv run pytest tests/unit/test_policies.py::test_name` — single test
- `uv run pytest tests/integration` — uses testcontainers (Postgres/Redis/Qdrant), **needs Docker**
- `uv run ruff check .` / `uv run ruff format .`
- `uv run mypy` — strict; covers `src` and `tests`
- `uv run alembic upgrade head` — migrations (`migrations/versions`)
- `uv run leadgen <preflight|contacts|index|budget|eval>` — operator CLI
- `uv run python scripts/export_openapi.py` (`--check` to verify) — regenerates `frontend/tests/fixtures/openapi.json`. **Run after any API schema/route change**; `tests/unit/test_openapi_snapshot.py` fails if the snapshot is stale.

Frontend (`cd frontend`, Node >=26.13): `npm run dev | build | lint | typecheck | test | check:bundle`. Single test: `npx vitest run tests/bff/csrf.test.ts`.

Stack (Docker Compose): `docker compose up -d --build` runs `migrate`, `api`, `worker`, `scheduler`, `ui` against managed Neon and Qdrant Cloud. Redis is Upstash or a container on the same host; production uses the container (`docker compose up -d redis` starts it by name). Add `--profile local-infra` for local Postgres/Redis/Qdrant. `bash scripts/gate_boot.sh` is the live boot gate. Process entrypoints:
- api: `uvicorn leadgen.main:create_app --factory`
- worker: `taskiq worker leadgen.workers.broker:broker --ack-type when_executed`
- scheduler: `taskiq scheduler leadgen.workers.scheduler:scheduler` (run exactly one instance)

`leadgen eval run` runs the real pipeline and spends Tavily/LLM credits; it is a pre-outreach gate (see `eval/README.md`), not a CI step. `leadgen preflight --only chat` checks just the model (tool call and retry) and opens no database.

## Architecture

Backend layering in `src/leadgen/`: `api/` (FastAPI routers under `v1/`, `X-API-Key` auth in `api/security.py`) → `services/` (business logic; the `PipelineDeps` bundle of clients/sessions/agents is built in `services/deps.py`) → `db/repositories/` (async SQLAlchemy + asyncpg) and `clients/` (Tavily, embeddings, Qdrant, Redis, Hunter, host probe). `agents/` holds pydantic-ai discovery, discovery filter, research, fact check and qualification agents; prompts are versioned markdown in `agents/prompts/` (the qualification one is selected via `LEADGEN_QUALIFICATION__PROMPT_VERSION`). `domain/` holds enums, schemas, errors and policies.

Pipeline (Taskiq on a Redis stream; names/timeouts/cron in `workers/names.py`): run → `discover_run` → per lead `enrich_and_qualify` → `index_lead` (QUALIFIED only) and `enrich_contacts` (if enabled). `research_again` researches one finished lead on request. The scheduler fires `sweep_stale` (re-kicks stale rows; this is the recovery mechanism, so there is no result backend; delayed retries are kept in Redis by `workers/schedule_source.py`) and a daily `purge_contacts`. The worker child process sets up its own logging in `workers/lifecycle.py::configure_worker_logging` (taskiq does not under Python 3.14's `forkserver`): only the `leadgen` logger prints INFO, never httpx, whose URLs can hold email addresses. Task bodies in `workers/tasks/` wrap service calls in `workers/stage.py::run_stage`, which records failures and decides retry vs. terminal.

Sector discovery filters each round's new domains with one LLM call (`agents/discovery_filter.py`) before they count toward the run. It must fail open: any error, timeout or spent budget keeps every domain and logs a WARNING. Titles, snippets and evidence never reach the logs.

The chat model can be Gemini through Google's OpenAI-compatible address (`openai:gemini-...`, LG-018). `agents/models.py` holds what differs: 50,000 tokens to think (`reasoning_headroom`), and `GeminiChatModel`, which counts thinking as output because Google leaves it out of `completion_tokens`. The limits in `workers/names.py`, `services/discovery.py` and `services/site_contacts.py` must fit three requests of 300 s; tests check the sums. See `docs/runbooks/gemini_cutover.md`.

Company research has two modes (`LEADGEN_RESEARCH__MODE`, LG-020). `pages` (default) must keep giving byte-identical evidence; `tests/golden/pages_snapshot_v2.json` checks it. `agent` runs `services/research_loop.py`: a tool-less agent (`agents/research.py`) returns facts and one move per turn, code runs the move and checks each fact (quote, same company in `services/company_match.py`, support in `services/fact_checks.py`, trust table in `domain/company_research.py`). A missed fact is fine, a wrong one is not. `services/evidence.py` gathers and `services/qualification.py` judges; credits and evidence survive a retry in Redis (`services/evidence_store.py`), so a scoring retry never researches again. The company card with people's names is never stored, and only counts, domains, reasons and error types may be logged. In agent mode every site is asked for `robots.txt` first (`utils/robots.py`); a refusal ends as `SiteRefused` and is never worked around through Tavily.

"Research again" (`services/research_again.py`, `workers/tasks/research_again.py`) has its own status on the lead (`research_status`) and changes a finished lead only through `replace_result`, the one documented bypass of `LEAD_TRANSITIONS` there. Its failures go to `research_error_type`, never to `error_logs`.

Every agent run goes through `BudgetGuard.record_llm`, which counts requests and tokens per model; prices are in `domain/prices.py` and need a manual update.

Lead/run status machines are `LEAD_TRANSITIONS` / `RUN_TRANSITIONS` in `domain/enums.py`; status changes must go through them.

Config: one `Settings` (`config/settings.py`), env prefix `LEADGEN_`, nested delimiter `__` (e.g. `LEADGEN_POSTGRES__DSN`), reads `.env` then `.env.local`, refuses unknown keys. Compose-only variables (`APP_ENV_FILE`, `INFRA_ENV_FILE`, `UI_ENV_FILE`) must never go in `.env`. Env files: `.env` (app), `compose.env` (Postgres container + `ALEMBIC_DATABASE_URL`), `ui.env` (console auth).

Frontend: the browser only talks to Next.js BFF routes in `frontend/src/app/api/bff/*`, which hold the API key and proxy to the backend (`lib/server/upstream.ts`; origin/CSRF guards in `lib/server/guards.ts`; Basic Auth in `proxy.ts`). Response shapes are zod schemas in `lib/api/schemas.ts`, contract-tested against the OpenAPI snapshot. Any new upstream operation the BFF calls must be added to `_BFF_OPERATIONS` in `tests/unit/test_openapi_snapshot.py`.

## Conventions enforced by tests/lint

- AST "hygiene" tests (`tests/unit/test_*_hygiene.py`, esp. `test_ops_hygiene.py`) allowlist the exact functions that may call `.get_secret_value()` and constrain outbound HTTP usage. New client/secret code must fit these allowlists or update them deliberately.
- Ruff bans `requests`, `psycopg2` and `scoped_session` (use async HTTP, asyncpg, one session per task) and enables bandit (`S`) rules.
- pytest runs `asyncio_mode=auto` with `DeprecationWarning` as error; shared helpers live in `tests/support`, and `tests/golden` holds render snapshots.
- Contact/PII error text is redacted by design; never put upstream messages in exceptions raised from the contacts stage.
- Managed-cloud DSN rules: Neon DSN uses the pooler host with `?ssl=require` (never `sslmode`/`channel_binding`), while `ALEMBIC_DATABASE_URL` uses the direct host; Upstash needs `rediss://` and eviction off. See `docs/runbooks/managed_cloud.md` and `docs/runbooks/openai_cutover.md`.
