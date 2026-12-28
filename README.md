# LeadGen

LeadGen is a B2B lead generation service. It finds companies that match a
target profile, checks that each one is a real fit using cited first-party
evidence, indexes the qualified ones for semantic search, and can optionally
find contacts for them. An operator runs it all from a private web console.

It is a Python 3.14 backend (a FastAPI API plus Taskiq workers on a Redis
stream) with a separate Next.js console in `frontend/`. It is built for a
single operator on a small host, using managed Postgres, Redis and vector
services that can scale to zero.

---

## Contents

1. [Overview & Capabilities](#1-overview--capabilities)
2. [System Architecture](#2-system-architecture)
3. [Repository Structure](#3-repository-structure)
4. [Prerequisites & Environment Setup](#4-prerequisites--environment-setup)
5. [Running the Stack](#5-running-the-stack)
6. [Operator CLI & Pre-Outreach Evaluation](#6-operator-cli--pre-outreach-evaluation)
7. [Testing & Quality Gates](#7-testing--quality-gates)
8. [Runbooks & Reference Docs](#8-runbooks--reference-docs)

---

## 1. Overview & Capabilities

| Capability | What it does |
|---|---|
| **Discovery** | A pydantic-ai discovery agent turns a run's brief into candidate company domains, using basic Tavily web searches. Platforms, known giants, marketplaces, directories and automation vendors (`utils/blocked_domains.py`) and the configured exclusion list are dropped before any research. In each search round one model call then reads the titles and snippets of the new domains and names those that clearly are not distributors or lie outside the region. Python drops one only when its evidence is really in that domain's results; if the call fails, every domain is kept. Sector runs look for independent companies of roughly 20 to 250 employees. |
| **Identity checks** | Before any paid search, a host probe rejects parked domains and domains that redirect elsewhere (`ParkedDomain`, `DomainRedirected`). |
| **Company research** | With `LEADGEN_RESEARCH__MODE=pages` (the default) the worker reads the company's homepage, picks at most five telling pages from its links (quote request, ordering, credit, careers, contact, about, integration) and fetches them with one Tavily Extract call. Tavily Map and one basic search step in only when the site gives too little. Pages are trimmed to the passages about orders, quotes and accounts, with a `[…]` line at every cut. `SiteUnreachable` and `NoEvidence` mark leads with nothing to read. |
| **Research agent** *(optional, `LEADGEN_RESEARCH__MODE=agent`)* | After the same first pages, an agent looks for seven things: how the company handles quotes and orders, online ordering, its software, staff and locations, ownership, hiring and signs of change. It has no tools: each turn it returns facts with quotes and one next step, and code carries the step out within 10 turns, 20 minutes and `LEADGEN_RESEARCH__MAX_CREDITS` Tavily credits. Code checks every quote, every outside page must be about the same company, and a second model call checks that the quote supports the claim. Each piece ends as found, sources disagree or not found, stored in `lead_research`. |
| **Sites that refuse us** *(agent mode)* | `robots.txt` is read before any page. A site that forbids or refuses our visitor is left alone, also through Tavily, and the lead fails as `SiteRefused`. |
| **Research again** | One click on a finished lead researches and scores it again. The old result stays until the new one is stored; at most 10 leads at a time, and a lead waits when the day's credits are used up. |
| **Enrichment & qualification** | A qualification agent scores each lead against the profile. Prompts are versioned (`agents/prompts/qualification_v{1..5}.md`). The default is `v3`; every version since `v2` stores cited quotes and marks which ones are first-party. `v5` also records the business type and the size the company states, and Python rejects manufacturers, automation vendors and companies that are too big. Use it only after it passes the evaluation. Leads that match configured disqualifier tokens are rejected. |
| **Semantic indexing** | `QUALIFIED` leads are embedded (OpenAI `text-embedding-3-small` by default) into Qdrant. Each collection records the model, dimension, distance and embedding host that built it, and the service will not start if those records don't match its settings. Postgres is the source of truth, so the index can always be rebuilt. |
| **Possible duplicates** | A lead that qualifies is compared with earlier ones. Two of three signals (same phone, same name, a link to the other lead's domain) mark it as a possible duplicate. Both leads stay, but the automatic, paid contact search is skipped for the marked one; the operator can still start it. |
| **Contact enrichment** *(optional, off by default)* | Hunter.io domain search for the decision makers of a small business (owner, president, general manager and similar), and email verification with daily credit budgets, a cap on queued requests, and automatic purging after the retention period. Contact data never appears in logs, CLI output, error text or CSV exports. |
| **Budgets** | Daily (UTC) meters for `tavily`, `llm`, `hunter_search` and `hunter_verify`, which can be capped, halted and resumed from the CLI. The console also shows today's cost per model in dollars and the credits left this month at Tavily and Hunter. |
| **Recovery** | A scheduled sweeper re-queues stale work. Because of this the queue keeps no result backend and no persisted retry schedule. |
| **Operator console** | A single-operator Next.js app for launching runs, watching progress, opening a lead's dossier (quotes and first-party badges), semantic search, CSV export and contact requests. It sits behind Basic Auth with origin and CSRF checks, and the API key never reaches the browser. |

### Lifecycles

Status changes go only through the transition tables in `domain/enums.py`.

```
Run:   PENDING ──► RUNNING ──► COMPLETED
                         └──► FAILED

Lead:  DISCOVERED ──► ENRICHING ──► QUALIFIED ──► INDEXED
            │              ├──► DISQUALIFIED
            └──────────────┴──► FAILED
```

### API surface

Every `/v1` route needs the `X-API-Key` header. The health routes need no key.

| Method & path | Purpose |
|---|---|
| `GET /healthz` | Liveness. Never touches Postgres, so a scale-to-zero database can stay asleep. |
| `GET /readyz` | Readiness of the pipeline dependencies. |
| `POST /v1/runs` · `GET /v1/runs` · `GET /v1/runs/{run_id}` | Launch a run (`202`), list runs, read one run. |
| `GET /v1/leads` · `GET /v1/leads/{lead_id}` · `GET /v1/leads/{lead_id}/detail` | List leads, read a lead, read its full dossier. |
| `GET /v1/leads/search?q=…` | Semantic search over the active Qdrant collection. |
| `GET /v1/leads/export` | CSV export of lead columns only, including business type, size, rejection reasons and the possible duplicate (capped by `LEADGEN_API__EXPORT_MAX_ROWS`). |
| `GET · POST …/request · DELETE …/{contact_id}` under `/v1/leads/{lead_id}/contacts` | Read, request (`202`) or delete contacts. Only available when contacts are enabled. |
| `POST /v1/leads/{lead_id}/research-again` · `GET /v1/research-again` | Research a lead again (`202`, or `409` with the reason), list the leads that wait or run. |
| `GET /v1/meta` | Non-secret system facts: environment, version, models, active collection, contact settings, today's budget usage and model cost, and the credits left at Tavily and Hunter. |

The OpenAPI document is checked in at `frontend/tests/fixtures/openapi.json`.

---

## 2. System Architecture

```
                    ┌──────────────────────────────────────────────┐
  Operator browser  │  ui  ·  Next.js console      127.0.0.1:3000  │
  ─── Basic Auth ──►│  Pages ──► BFF routes /api/bff/*             │
                    │  (origin/CSRF guards; holds the API key)     │
                    └──────────────────────┬───────────────────────┘
                                           │ HTTP + X-API-Key
                    ┌──────────────────────▼───────────────────────┐
                    │  api  ·  FastAPI / uvicorn   127.0.0.1:8000  │
                    │  /healthz  /readyz  /v1/{runs,leads,meta,…}  │
                    └───────┬──────────────────────────┬───────────┘
              reads/writes  │                          │ kicks tasks
                            │                          ▼
                            │            ┌───────────────────────────┐
                            │            │  Redis stream (Taskiq)    │◄── scheduler (exactly 1)
                            │            └─────────────┬─────────────┘     • sweep_stale (cron, re-queues stale rows)
                            │                          │                   • purge_contacts (daily 03:23 UTC)
                            │                          ▼
                            │            ┌──────────────────────────────────────────────┐
                            │            │  worker  ·  taskiq worker (ack when executed)│
                            │            │                                              │
                            │            │  discover_run ──► enrich_and_qualify (per    │
                            │            │                   lead)                      │
                            │            │                     ├──► index_lead          │
                            │            │                     │    (QUALIFIED only)    │
                            │            │                     └──► enrich_contacts     │
                            │            │                          (if enabled)        │
                            │            └───┬──────────┬──────────┬──────────┬─────────┘
                            ▼                ▼          ▼          ▼          ▼
  ┌────────────────────────────────┐   ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐
  │ PostgreSQL (Neon)              │   │ Tavily   │ │ OpenAI   │ │ Qdrant   │ │ Hunter.io│
  │ runs, leads, contacts,         │   │ search   │ │ chat +   │ │ (Cloud)  │ │ optional │
  │ vector_collections · truth     │   │          │ │ embedding│ │ vectors  │ │ contacts │
  └────────────────────────────────┘   └──────────┘ └──────────┘ └──────────┘ └──────────┘

  Redis (Upstash) carries the task stream, the daily budget meters and the worker heartbeat ping.
```

**How it works**

- **Layering.** In `src/leadgen/`: `api/` (routers, `X-API-Key` auth) → `services/`
  (business logic; `services/deps.py` builds the `PipelineDeps` bundle of clients,
  sessions and agents) → `db/repositories/` (async SQLAlchemy + asyncpg) and
  `clients/` (Tavily, embeddings, Qdrant, Redis, Hunter, host probe).
- **Tasks.** Task names, timeouts and cron entries live in `workers/names.py`.
  Every task body runs through `workers/stage.py::run_stage`, which records
  failures and decides between retry and a terminal state.
- **Recovery.** `sweep_stale` re-queues rows that have stalled. Its interval is
  set by `LEADGEN_SWEEPER__INTERVAL_MINUTES` (1–60; use 30 or 60 on Neon). The
  worker acknowledges a task only after it runs. A worker that fails 5 Redis
  pings in a row stops itself, and Docker restarts it.
- **Trust boundary.** Both published ports bind to `127.0.0.1`. For remote access,
  put Tailscale Serve or Cloudflare Access in front of `:3000` (see
  `frontend/README.md`). Do not expose `:8000`.

### Tech stack

| Layer | Technologies |
|---|---|
| **Backend** | Python 3.14, FastAPI, Uvicorn, Pydantic v2 / pydantic-settings, httpx |
| **AI / Agents** | pydantic-ai (OpenAI provider; default `openai:gpt-4o-mini`), OpenAI embeddings (`text-embedding-3-small`, 1536 dimensions), Tavily search, versioned markdown prompts |
| **Data & Queue** | PostgreSQL 17 / Neon (SQLAlchemy 2 async + asyncpg, Alembic), Qdrant / Qdrant Cloud, Redis 7 / Upstash (Taskiq + taskiq-redis streams) |
| **Frontend** | Next.js 16, React 19, TypeScript 5.9, TanStack Query, zod, react-hook-form, Tailwind CSS 4, Radix UI |
| **Tooling / Observability** | uv, Ruff (incl. bandit rules), mypy (strict), pytest + testcontainers, Vitest, ESLint, Docker Compose, Logfire / OpenTelemetry |

---

## 3. Repository Structure

```
Lead_Gen/
├── src/leadgen/
│   ├── api/              # FastAPI app: health routes, v1 routers, X-API-Key security
│   ├── agents/           # pydantic-ai discovery, filter, research, fact check & qualification agents
│   │   └── prompts/      #   versioned prompts (discovery_v1..v3, discovery_filter_v1, research_v1,
│   │                     #   fact_check_v1, qualification_v1..v5)
│   ├── services/         # business logic: discovery, qualification, indexing, search,
│   │                     #   contacts, budget, exports, evaluation, vector admin
│   ├── workers/          # Taskiq broker, scheduler, stage runner, heartbeat
│   │   └── tasks/        #   discovery, qualification, indexing, contacts, sweeper, purge
│   ├── db/               # engine, ORM models, repositories
│   ├── clients/          # Tavily, embeddings, Qdrant, Redis, Hunter, host probe
│   ├── domain/           # enums & status machines, schemas, errors, policies
│   ├── config/           # Settings (LEADGEN_*), telemetry
│   ├── cli/              # `leadgen` operator CLI
│   └── main.py           # create_app() factory
├── frontend/             # Next.js operator console (see frontend/README.md)
│   └── src/
│       ├── app/          #   pages (runs, leads) + BFF routes under api/bff/
│       ├── lib/          #   API zod schemas, server-only upstream client & guards
│       └── proxy.ts      #   Basic Auth
├── migrations/           # Alembic environment and versions (0001 … 0008)
├── scripts/
│   ├── export_openapi.py #   regenerate / --check the OpenAPI snapshot
│   └── gate_boot.sh      #   live boot gate for the full stack
├── eval/                 # pre-outreach evaluation: labels.toml + README
├── docs/runbooks/        # managed cloud setup, OpenAI cutover, GCP VM deploys
├── tests/                # unit, integration (testcontainers), golden snapshots
├── docker-compose.yml    # migrate, api, worker, scheduler, ui (+ local-infra profile)
├── Dockerfile            # backend image (leadgen-app)
├── .env.example          # app settings template
├── compose.env.example   # Postgres container + Alembic DSN template
└── ui.env.example        # console auth template
```

---

## 4. Prerequisites & Environment Setup

### Runtime requirements

| Tool | Version | Used for |
|---|---|---|
| Python | 3.14+ | backend |
| [uv](https://docs.astral.sh/uv/) | current | dependency and venv management (`uv.lock`) |
| Node.js | `>=26.13 <27`, with npm | frontend |
| Docker & Docker Compose | Compose v2 with profiles | full stack, integration tests, boot gate |

You also need API keys for **Tavily** and **OpenAI** (chat and embeddings),
and a **Hunter.io** key if you turn on contacts.

### The three environment files

The configuration is split across three files on purpose, and each container
reads only the files it needs. Copy the templates and replace every placeholder.
None of these files may be committed.

```bash
cp .env.example .env
cp compose.env.example compose.env
cp ui.env.example ui.env
```

| File | Read by | Holds |
|---|---|---|
| `.env` | `migrate`, `api`, `worker`, `scheduler` (and the CLI) | **Only** `LEADGEN_*` application settings |
| `compose.env` | `migrate` (always), `postgres` (with `local-infra`) | `ALEMBIC_DATABASE_URL`, and `POSTGRES_*` for local mode |
| `ui.env` | `ui` | Console Basic Auth and allowed origins |

**`.env`: application settings.** These map onto one `Settings` object
(`config/settings.py`). Keys use the `LEADGEN_` prefix, and `__` separates
nested fields. Settings load from `.env` and then `.env.local`, which overrides
it (handy for `localhost` values when running outside Compose). **Unknown keys
are rejected.** Write `null` to unset an optional value.

```dotenv
# Required
LEADGEN_POSTGRES__DSN=postgresql+asyncpg://<user>:<password>@<pooler-host>/leadgen?ssl=require
LEADGEN_REDIS__URL=rediss://default:<password>@<host>:6379/0
LEADGEN_TAVILY__API_KEY=<tavily-api-key>
LEADGEN_LLM__API_KEY=<openai-api-key>
LEADGEN_EMBEDDING__API_KEY=<openai-api-key>
LEADGEN_QDRANT__URL=https://<cluster>.cloud.qdrant.io:6333
LEADGEN_QDRANT__API_KEY=<qdrant-api-key>

# Required by the console (Compose passes it to ui as LEADGEN_API_KEY); 32+ characters
LEADGEN_API__API_KEY=<random-32+-chars>          # e.g. openssl rand -hex 32

# Common options
LEADGEN_APP__ENVIRONMENT=production              # production requires the API key and a Logfire token
LEADGEN_TELEMETRY__LOGFIRE_TOKEN=<logfire-token>
LEADGEN_SWEEPER__INTERVAL_MINUTES=30             # 1, 2, 5, 10, 15, 30 or 60
LEADGEN_QDRANT__COLLECTION_NAME=qualified_leads
LEADGEN_QUALIFICATION__PROMPT_VERSION=v3
LEADGEN_PIPELINE__HOST_PROBE=true
LEADGEN_LLM__MODEL=openai:gpt-4o-mini            # reasoning models (o*, gpt-5*, gemini-*): LEADGEN_LLM__TEMPERATURE=null
LEADGEN_RESEARCH__MODE=pages                     # or agent, after the evaluation passed
LEADGEN_BUDGET__TAVILY_DAILY=null                # credits per UTC day; null = uncapped
LEADGEN_BUDGET__LLM_REQUESTS_DAILY=null
LEADGEN_CONTACTS__ENABLED=false                  # Hunter.io contacts stay off unless enabled
LEADGEN_CONTACTS__HUNTER_API_KEY=
```

`.env.example` is the full, annotated reference. It covers worker tuning,
budgets, compliance lists (`EXCLUDE_DOMAINS`, `DISQUALIFIER_TOKENS`) and contact
retention.

**`compose.env`: database container and migrations.**

```dotenv
# Always required: DIRECT (non-pooler) host, used only by Alembic
ALEMBIC_DATABASE_URL=postgresql+asyncpg://<user>:<password>@<direct-host>/leadgen?ssl=require

# Only with --profile local-infra (password must match LEADGEN_POSTGRES__DSN)
POSTGRES_USER=leadgen
POSTGRES_PASSWORD=<password>
POSTGRES_DB=leadgen
```

**`ui.env`: console sign-in.**

```dotenv
UI_BASIC_AUTH_USER=operator                      # 3–64 characters, no colon
UI_BASIC_AUTH_PASSWORD=<24+-chars>               # e.g. openssl rand -base64 32
# UI_ALLOWED_ORIGINS=http://127.0.0.1:3000,http://localhost:3000
```

The console won't start if these rules are broken. It names the bad variables
but never prints their values.

> **Compose-only variables.** `APP_ENV_FILE`, `INFRA_ENV_FILE` and `UI_ENV_FILE`
> point Compose at other files. Set them in your shell or with `--env-file`.
> Never put them in `.env`, and never give them a `LEADGEN_` prefix.
>
> Compose interpolates `LEADGEN_API__API_KEY` for the `ui` service, so **every**
> `docker compose` command needs it set and a `ui.env` file present.

### Managed-cloud requirements

| Service | Requirement |
|---|---|
| **Neon** (Postgres) | `LEADGEN_POSTGRES__DSN` uses the **pooler** host. `ALEMBIC_DATABASE_URL` uses the **direct** host. Both end in `?ssl=require`. **Never** use `sslmode` or `channel_binding`: asyncpg rejects them and the service won't start. Neon's copy-paste string often includes them, so delete them. Cap autoscaling at 0.25–0.5 CU and set the sweeper to 30 or 60 minutes so the database can suspend between sweeps. |
| **Upstash** (Redis) | Use the `rediss://` scheme (TLS is required). Turn **eviction off**. Choose pay-as-you-go with a budget cap, in the region closest to your host. |
| **Qdrant Cloud** | Keep the `:6333` port in the URL. Free clusters are suspended after a week without use and deleted after four. Rebuild from Postgres with `leadgen index reindex`, and don't add keep-alive traffic. |

The cost models, the upgrade steps and the full cutover checklist are in
[`docs/runbooks/managed_cloud.md`](docs/runbooks/managed_cloud.md).

---

## 5. Running the Stack

### Docker Compose: managed cloud (default)

Runs `migrate`, `api`, `worker`, `scheduler` and `ui` on your host, against Neon,
Upstash and Qdrant Cloud:

```bash
docker compose up -d --build
docker compose run --rm api leadgen preflight
docker compose ps
```

Expected result: there are no `postgres`, `redis` or `qdrant` containers;
`api`, `worker` and `ui` are healthy; `scheduler` is running; and `preflight`
prints `ok` for postgres, redis, embeddings, chat and qdrant.

| Service | Command | Notes |
|---|---|---|
| `migrate` | `alembic upgrade head` | Runs once. Every app service waits for it to finish successfully. |
| `api` | `uvicorn leadgen.main:create_app --factory` | `127.0.0.1:8000`. Health check is `/healthz`. |
| `worker` | `taskiq worker leadgen.workers.broker:broker --ack-type when_executed` | Health is based on a heartbeat file. Stop grace period is 60 s. |
| `scheduler` | `taskiq scheduler leadgen.workers.scheduler:scheduler` | **Run exactly one instance.** |
| `ui` | Next.js | `127.0.0.1:3000`. Read-only filesystem, all capabilities dropped. |

Open <http://127.0.0.1:3000> and sign in with the `ui.env` credentials.

### Docker Compose: local infrastructure

Starts Postgres 17, Redis 7 (append-only, `noeviction`) and Qdrant in containers too:

```bash
docker compose --profile local-infra up -d --build
```

For local mode, use the Compose service hostnames in `.env` (`postgres`, `redis`,
`qdrant`, as in `.env.example`). `compose.env` also needs `POSTGRES_*` and an
`ALEMBIC_DATABASE_URL` that points at `postgres:5432`. `LEADGEN_QDRANT__API_KEY`
must be set, because the local Qdrant starts with it.

### Database migrations

Compose applies migrations automatically through the `migrate` service. To run
them yourself:

```bash
docker compose run --rm migrate                  # inside Compose (reads compose.env)

# or from the host; Alembic reads only ALEMBIC_DATABASE_URL (the direct host)
ALEMBIC_DATABASE_URL='postgresql+asyncpg://<user>:<password>@<direct-host>/leadgen?ssl=require' \
  uv run alembic upgrade head
```

### Live boot gate

```bash
bash scripts/gate_boot.sh
```

This brings up a separate, throwaway Compose project (`leadgen-gate`) with local
infrastructure and fake provider keys. It checks that every service becomes
healthy, that `/readyz` returns `200`, and that nothing restarts within 60 s.
It then stops Redis to confirm the worker turns unhealthy, and starts Redis
again to confirm the worker recovers. It ends by printing `G9 PASS` or
`G9 FAIL`, plus logs on failure, and tears itself down (including volumes).
Ports `8000` and `3000` must be free, so stop your own stack before running it.

### Local development (without containers for the app)

Run Postgres, Redis and Qdrant however you like (for example
`docker compose --profile local-infra up -d postgres redis qdrant`, with their
ports published using the commented dev override in `docker-compose.yml`). Then
put the `localhost` DSNs and URLs in `.env.local`.

```bash
uv sync

# API (http://127.0.0.1:8000)
uv run uvicorn leadgen.main:create_app --factory --reload

# Worker (separate terminal)
uv run taskiq worker leadgen.workers.broker:broker --ack-type when_executed

# Scheduler (separate terminal; exactly one)
uv run taskiq scheduler leadgen.workers.scheduler:scheduler
```

Console (Node `>=26.13 <27`):

```bash
cd frontend
npm ci
export LEADGEN_API_URL=http://127.0.0.1:8000
export LEADGEN_API_KEY=<same as LEADGEN_API__API_KEY>
export UI_BASIC_AUTH_USER=operator UI_BASIC_AUTH_PASSWORD=<24+-chars>
npm run dev                                       # http://127.0.0.1:3000
```

---

## 6. Operator CLI & Pre-Outreach Evaluation

The `leadgen` CLI reads the same `Settings` as the services. Run it on the host
with `uv run leadgen …`, or inside the stack with
`docker compose run --rm api leadgen …`. Exit codes are `0` for success, `1`
when the operation failed or was refused, and `2` for bad usage or
configuration. Output contains only ids, counts and error types, never contact
data.

| Command | Purpose |
|---|---|
| `leadgen preflight [--skip-chat] [--only <name>]` | Checks Postgres, Redis, embeddings, chat and Qdrant against the current settings. `--only` (repeatable) runs just the named checks: `postgres`, `redis`, `embeddings`, `chat`, `qdrant`. Writes nothing. Every line must start with `ok`. |
| `leadgen index status` | Lists collections with their recorded model, dimension, distance, host, point count, and `active` / `matches_settings` flags. |
| `leadgen index adopt --collection <name> --yes` | Records that an existing collection was built with the current settings. It stamps the embedding host and never overwrites a host that is already recorded. |
| `leadgen index reindex --target <name> --yes` | Re-embeds every indexed lead from Postgres into another collection. It is idempotent and safe to rerun, and it spends embedding tokens. |
| `leadgen index drop --collection <name> --confirm <name>` | Deletes a retired collection. It refuses the active collection, and the deletion cannot be undone. |
| `leadgen budget show` | Shows today's (UTC) usage per meter. |
| `leadgen budget halt\|resume --meter <tavily\|llm\|hunter_search\|hunter_verify>` | Stops spending on a meter for the rest of today, or lifts that halt. |
| `leadgen contacts backfill [--run-id ID] [--min-score N] [--limit N] [--dry-run \| --yes]` | Searches for contacts on qualified leads that never had a search. Skips possible duplicates. |
| `leadgen contacts purge [--dry-run]` | Deletes contacts older than `LEADGEN_CONTACTS__RETENTION_DAYS`. This also runs daily as `purge_contacts`. |
| `leadgen eval run --labels <file> [--category C \| --limit N \| --domain D ...] [--record PATH \| --replay PATH[@SHA256] ...]` | Runs the evaluation suite (below). A selection (`--category`, `--limit`, `--domain`) is never scored. `--replay` can be repeated. `--dump-rejections DIR` writes one file per rejected answer for triage. |
| `leadgen eval compare <report> <report> [<report> ...]` | Counts how often verdicts differ between eval reports on the same evidence. Free: it only reads the files. |
| `leadgen eval research --replay PATH [...]` | Compares a recorded agent research with the answers in `eval/research_answers.toml`. Free. |

### Pre-outreach evaluation

> **`leadgen eval run` runs the real pipeline and spends Tavily and LLM
> credits.** It is a deliberate **pre-outreach gate**, not a CI step. Do not use
> lead scores for outreach until a full run over reviewed cases returns `PASS`.

```bash
docker compose run --rm -v ./eval:/eval:ro api \
  leadgen eval run --labels /eval/labels.toml > eval-report.json
```

- It runs the host probe, Tavily and the LLM on the labelled domains in
  `eval/labels.toml`, and writes **nothing** to Postgres or Qdrant.
- Stdout is a single JSON document (`verdict` + per-case `report`). Exit code
  `0` means `PASS`. `FAIL` and `INCOMPLETE` exit non-zero. Stderr shows a table
  of the pages each case's research found.
- Only cases marked `reviewed = true` are scored. Any unreviewed case, any
  subset run (`--category` / `--limit` / `--domain`), any provider error, or going over the
  per-case cost guard makes the verdict `INCOMPLETE`. One exception: a single
  case per run whose answer fails the quote check after all retries is
  tolerated and counted as not qualified (see `eval/README.md`).
- Pass criteria P1–P9 cover identity failures, recall ≥ 0.70, precision ≥ 0.80,
  no qualified directories or placeholder sites, ≥ 90% first-party quotes,
  company names without legal suffixes, at most one qualified manufacturer,
  vendor or already automated company, and no qualified company that visibly has
  more than 500 employees or at least 50 locations.

The labels schema, minimum case counts per category and review process are in
[`eval/README.md`](eval/README.md).

---

## 7. Testing & Quality Gates

### Backend

```bash
uv run pytest tests/unit                          # fast, no infrastructure
uv run pytest tests/unit/test_policies.py::<test> # a single test
uv run pytest tests/integration                   # testcontainers: Postgres, Redis, Qdrant (needs Docker)

uv run ruff check .                               # lint (incl. bandit security rules)
uv run ruff format .                              # format
uv run mypy                                       # strict, over src/ and tests/
```

pytest runs with `asyncio_mode=auto` and treats `DeprecationWarning` as an error.

### Frontend

```bash
cd frontend
npm run typecheck
npm run lint                                      # --max-warnings=0
npm run test                                      # Vitest
npm run build
npm run check:bundle                              # fails if server secrets leak into the client bundle
npx vitest run tests/bff/csrf.test.ts             # a single test file
```

### API contract snapshot

The console's zod response schemas are contract-tested against a checked-in
OpenAPI snapshot. **After any API schema or route change**, regenerate it:

```bash
uv run python scripts/export_openapi.py           # writes frontend/tests/fixtures/openapi.json
uv run python scripts/export_openapi.py --check   # verify only
```

`tests/unit/test_openapi_snapshot.py` fails when the snapshot is stale.

### Release checks

| Gate | Command | When |
|---|---|---|
| Unit tests, lint, types | `pytest tests/unit`, `ruff check`, `mypy`, frontend checks | Every change |
| Integration tests | `pytest tests/integration` | Before merging changes to persistence, queue or index code |
| Boot gate | `bash scripts/gate_boot.sh` | Before deploying a new image |
| Managed cutover checklist | [`managed_cloud.md`](docs/runbooks/managed_cloud.md#cutover-checklist) | When standing up or migrating an environment |
| Evaluation | `leadgen eval run` | Before using scores for outreach (spends credits) |

---

## 8. Runbooks & Reference Docs

| Document | Covers |
|---|---|
| [`docs/runbooks/managed_cloud.md`](docs/runbooks/managed_cloud.md) | Provisioning Neon, Upstash and Qdrant Cloud; cost models; managed and local modes; upgrading from earlier releases; the cutover checklist (qualification, Hunter free tier, recovery drills, remote access, UI review, evaluation, backups). |
| [`docs/runbooks/openai_cutover.md`](docs/runbooks/openai_cutover.md) | Moving chat and embeddings to the official OpenAI API: adopting the old collection, reindexing into a new one, switching, verifying, rollback and retirement. |
| [`docs/runbooks/gcp_vm.md`](docs/runbooks/gcp_vm.md) | The production VM: first deploy, `scripts/deploy.sh` updates and `--rollback`, the console tunnel, stopping and starting the VM. |
| [`eval/README.md`](eval/README.md) | The evaluation suite: running it, the labels file, the review process, pass criteria and the cost guard. |
| [`frontend/README.md`](frontend/README.md) | Console environment rules, remote access through Tailscale or Cloudflare Access, and local development. |
| [`.env.example`](.env.example) · [`compose.env.example`](compose.env.example) · [`ui.env.example`](ui.env.example) | Annotated configuration templates. |
| [`CLAUDE.md`](CLAUDE.md) | Contributor and agent conventions enforced by tests and lint. |
