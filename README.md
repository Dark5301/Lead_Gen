# LeadGen

LeadGen is a B2B lead generation service. It finds companies that match a
target profile, checks that each one is a real fit using quotes from the
company's own pages, and indexes the qualified ones for semantic search. It
keeps the contact details a qualified company publishes on its own site, and
can also search for decision makers at Hunter.io. An operator runs it all from
a private web console.

It is a Python 3.14 backend (a FastAPI API plus Taskiq workers on a Redis
stream) with a separate Next.js console in `frontend/`. It is built for a
single operator on a small host.

## Contents

1. [Overview & Capabilities](#1-overview--capabilities)
2. [System Architecture](#2-system-architecture)
3. [Repository Structure](#3-repository-structure)
4. [Prerequisites & Environment Setup](#4-prerequisites--environment-setup)
5. [Running the Stack](#5-running-the-stack)
6. [Operator CLI & Pre-Outreach Evaluation](#6-operator-cli--pre-outreach-evaluation)
7. [Testing & Quality Gates](#7-testing--quality-gates)
8. [Runbooks & Reference Docs](#8-runbooks--reference-docs)

## 1. Overview & Capabilities

### How a run works

There are two kinds of run. Both hold at most 10 companies.

- **Seed run:** you give the domains. More than 10 different domains are refused
  with a `422`. Invalid and blocked domains are sent back as rejected, and a
  domain that is already a lead is skipped.
- **Sector run:** you give a sector, a region and optional keywords. The service
  works in rounds: one model call plans searches, Tavily runs them, and one model
  call drops domains that clearly do not fit. A run makes at most 4 planning
  calls and 10 searches. It stops earlier when it has 10 new companies, when a
  round finds nothing new, or when time or the day's budget runs out.

Then each company goes through these steps:

1. **Identity check.** A host probe opens the homepage. Parked domains, domains
   that redirect to another domain, names without DNS and private addresses fail.
2. **Research.** The worker collects pages about the company (see the two
   research modes below). A configured disqualifier phrase on the company's own
   pages ends the lead here.
3. **Scoring.** The qualification agent reads the pages. It returns a score from
   1 to 10 and the quotes behind it. A quote that is not on the page is refused.
4. **Decision.** Python, not the model, decides: `QUALIFIED` or `DISQUALIFIED`.
5. **Duplicate check.** A qualified lead is compared with earlier leads. The mark
   is saved together with the result.
6. **Website contacts.** For a qualified lead, contact details on its own pages
   are saved.
7. **Indexing and Hunter.** Two separate tasks start: one puts the lead into
   Qdrant, the other searches Hunter.io. The Hunter task needs contacts to be on
   and is skipped for a possible duplicate.

A company waits before step 1 while the day's Tavily or LLM budget is spent.

### Who is kept and who is rejected

The target is an independent distributor with 20 to 250 employees that still
handles quotes or orders by hand. With prompt `v5`, a company is rejected for any
of these reasons, and every reason is stored:

| Reason | When |
|---|---|
| `manufacturer` | It mainly sells goods it makes itself. |
| `automation_vendor` | It mainly sells software, AI or automation. |
| `too_big` | It states more than 500 employees. Or it states no headcount and at least 50 locations. |
| `no_manual_work` | Its pages show no work that automation could take over. |
| `low_score` | The score is below `LEADGEN_QUALIFICATION__MIN_AI_READINESS_SCORE` (7). |
| `few_own_quotes` | There are fewer quotes from its own pages than `LEADGEN_QUALIFICATION__MIN_SOURCE_QUOTES` (1). |

A size counts only when a quote on the company's own pages states it. A company
that states no size is not rejected for its size. Older prompts know neither the
business type nor the size, so the first three reasons exist for `v5` only.

### Capabilities

| Capability | What it does |
|---|---|
| **Discovery** | Platforms, known giants, marketplaces, directories and automation vendors (`utils/blocked_domains.py`) and your own exclusion list are dropped before any research. The model that filters search results must prove each drop with text from that domain's results. If the call fails, every domain is kept. |
| **Research: `pages` mode** *(default)* | Reads the homepage and picks at most five telling pages from its links (quote request, ordering, credit, careers, contact, about, integration). Tavily Extract fetches them. Tavily Map and one basic search help only when the site gives too little. Pages are trimmed to the passages about orders, quotes and accounts. |
| **Research: `agent` mode** | After the same first pages, an agent looks for seven things: quoting and ordering, online ordering, software, staff and locations, ownership, hiring and signs of change. It has no tools: it returns facts and one next step, and code carries the step out. The limits are 10 turns, 20 minutes and `LEADGEN_RESEARCH__MAX_CREDITS` Tavily credits. Code checks every quote and that an outside page is about the same company. A second model call checks that the quote supports the claim. |
| **Sites that refuse us** *(`agent` mode)* | `robots.txt` is read before any page. A site that forbids or refuses our visitor is left alone, also through Tavily. The lead fails as `SiteRefused`. |
| **Research again** | One click on a finished lead researches and scores it again. The old result stays until the new one is stored. At most 10 leads can wait or run at a time. |
| **Semantic indexing** | Qualified leads are embedded into Qdrant. Each collection records the model, dimension, distance and embedding host that built it. The service does not start if that record does not match its settings. Postgres is the source of truth, so the index can always be rebuilt. |
| **Possible duplicates** | Two of three signals mark a lead: same phone, same name, or a link to the other lead's domain. Both leads stay. Only the automatic, paid contact search is skipped for the marked one, and the operator can still start it. |
| **Website contacts** | For each qualified lead: emails on its own domain, phone numbers, a contact page, and people named with their role. Everything comes from the company's own pages. A person is kept only when a quote on the page holds both the name and the role. This step never changes a lead's status or score. |
| **Hunter contacts** *(off by default)* | Searches Hunter.io for the decision makers of a small business (owner, president, general manager and similar) and verifies their emails, within daily credit budgets. |
| **Privacy** | Hunter and website contacts are purged after the same retention period (`LEADGEN_CONTACTS__RETENTION_DAYS`, 365 by default). The email of a deleted contact is never saved again. Contact data never appears in logs, CLI output, error text or CSV exports. |
| **Budgets** | Daily (UTC) meters for `tavily`, `llm`, `hunter_search` and `hunter_verify`. They can be capped in the settings, and halted and resumed from the CLI. The console also shows today's cost for models with a known price, and the credits left at Tavily and Hunter. |
| **Recovery** | A scheduled sweeper queues stalled work again. |
| **Operator console** | A single-operator Next.js app: launch runs, watch progress, open a lead with its quotes, search, export CSV and manage contacts. It sits behind Basic Auth with origin and CSRF checks. The API key never reaches the browser. |

### Lifecycles

Status changes follow the transition tables in `domain/enums.py`.

```
Run:   PENDING ──► RUNNING ──► COMPLETED
          └───────────┴──────► FAILED

Lead:  DISCOVERED ──► ENRICHING ──┬──► QUALIFIED ──► INDEXED
            │             │       ├──► DISQUALIFIED
            └─────────────┴───────┴──► FAILED ◄── QUALIFIED
```

"Research again" has its own small status on the lead. It is the one exception to
the lead table: it replaces the result of a finished lead in one step.

### API surface

`/v1` routes check the `X-API-Key` header when `LEADGEN_API__API_KEY` is set.
Production refuses to start without that key. The health routes need no key.

| Method & path | Purpose |
|---|---|
| `GET /healthz` | Liveness. Never touches Postgres, so a scale-to-zero database can stay asleep. |
| `GET /readyz` | Checks that Postgres answers, and nothing else. `503` when it does not. |
| `POST /v1/runs` · `GET /v1/runs` · `GET /v1/runs/{run_id}` | Launch a run (`202`), list runs, read one run. |
| `GET /v1/leads` · `GET /v1/leads/{lead_id}` · `GET /v1/leads/{lead_id}/detail` | List leads, read a lead, read its full dossier. |
| `GET /v1/leads/search?q=…` | Semantic search over the active Qdrant collection. |
| `GET /v1/leads/export` | CSV export of lead columns, never contacts. Capped by `LEADGEN_API__EXPORT_MAX_ROWS`. |
| `GET /v1/leads/{lead_id}/contacts` | Read the Hunter and website contacts of a lead. |
| `POST /v1/leads/{lead_id}/contacts/request` | Start a Hunter search (`202`). `409` when contacts are off, the lead does not qualify, or a search or research is in progress. |
| `DELETE /v1/leads/{lead_id}/contacts/{contact_id}` | Delete one Hunter contact. |
| `DELETE /v1/leads/{lead_id}/contacts/site/{item_id}` | Delete one website contact. |
| `POST /v1/leads/{lead_id}/research-again` · `GET /v1/research-again` | Research a lead again (`202`, or `409` with the reason), list the leads that wait or run. |
| `GET /v1/meta` | Non-secret system facts: environment, version, models, active collection, contact settings, budget usage, model cost and credits left. |

Reading and deleting contacts works with Hunter off, because website contacts are
always kept. Every contacts route returns `403` when no API key is configured.

The OpenAPI document is checked in at `frontend/tests/fixtures/openapi.json`.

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
                            │            │  research_again ──► the same for one finished│
                            │            │  (on request)       lead                     │
                            │            │                     ├──► index_lead          │
                            │            │                     │    (QUALIFIED only)    │
                            │            │                     └──► enrich_contacts     │
                            │            │                          (if enabled)        │
                            │            └───┬──────────┬──────────┬──────────┬─────────┘
                            ▼                ▼          ▼          ▼          ▼
  ┌────────────────────────────────┐   ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐
  │ PostgreSQL (Neon)              │   │ Tavily   │ │ OpenAI or│ │ Qdrant   │ │ Hunter.io│
  │ runs, leads, lead_research,    │   │ search,  │ │ Gemini:  │ │ (Cloud)  │ │ optional │
  │ contacts, site_contacts,       │   │ map,     │ │ chat +   │ │ vectors  │ │ contacts │
  │ vector_collections · truth     │   │ extract  │ │ embedding│ │          │ │          │
  └────────────────────────────────┘   └──────────┘ └──────────┘ └──────────┘ └──────────┘

  Redis is Upstash or a container on the same host. It carries the task stream, delayed
  retries, the daily budget meters and the worker's heartbeat ping.
```

**How it works**

- **Layering.** In `src/leadgen/`: `api/` (routers, `X-API-Key` auth) → `services/`
  (business logic; `services/deps.py` builds the `PipelineDeps` bundle of clients,
  sessions and agents) → `db/repositories/` (async SQLAlchemy + asyncpg) and
  `clients/` (Tavily, embeddings, Qdrant, Redis, Hunter, host probe).
- **Models.** Chat and embeddings come from OpenAI or any OpenAI-compatible
  address, including Google Gemini. Each has its own key and base URL.
- **Tasks.** Task names, timeouts and the purge time live in `workers/names.py`.
  The task bodies for runs and leads go through `workers/stage.py::run_stage`,
  which records failures and decides between a retry and a terminal state.
  `research_again` handles its own failures, and a failure never changes the old
  result.
- **Recovery.** `sweep_stale` queues rows that have stalled again. Its interval is
  set by `LEADGEN_SWEEPER__INTERVAL_MINUTES` (use 30 or 60 on Neon). The worker
  acknowledges a task only after it ran. By default a worker that fails 5 Redis
  pings in a row stops itself, and Docker restarts it.
- **Trust boundary.** Both published ports bind to `127.0.0.1`. For remote access,
  put Tailscale Serve or Cloudflare Access in front of `:3000` (see
  [`frontend/README.md`](frontend/README.md)). Do not expose `:8000`.

### Tech stack

| Layer | Technologies |
|---|---|
| **Backend** | Python 3.14, FastAPI, Uvicorn, Pydantic v2 / pydantic-settings, httpx |
| **AI / Agents** | pydantic-ai, chat and embedding models from OpenAI or an OpenAI-compatible address (including Gemini), Tavily, versioned markdown prompts |
| **Data & Queue** | PostgreSQL 17 / Neon (SQLAlchemy 2 async + asyncpg, Alembic), Qdrant / Qdrant Cloud, Redis 7 / Upstash (Taskiq + taskiq-redis streams) |
| **Frontend** | Next.js 16, React 19, TypeScript 5.9, TanStack Query, zod, react-hook-form, Tailwind CSS 4, Radix UI |
| **Tooling / Observability** | uv, Ruff (incl. bandit rules), mypy (strict), pytest + testcontainers, Vitest, ESLint, Docker Compose, Logfire / OpenTelemetry |

## 3. Repository Structure

```
Lead_Gen/
├── src/leadgen/
│   ├── api/              # FastAPI app: health routes, v1 routers, X-API-Key security
│   ├── agents/           # pydantic-ai agents: discovery, discovery filter, research, fact check,
│   │   │                 #   qualification, site people
│   │   └── prompts/      #   versioned prompts (discovery_v1..v3, discovery_filter_v1, research_v1,
│   │                     #   fact_check_v1, qualification_v1..v5, site_people_v1)
│   ├── services/         # business logic: discovery, research, qualification, indexing, search,
│   │                     #   contacts, website contacts, budget, exports, evaluation, vector admin
│   ├── workers/          # Taskiq broker, scheduler, stage runner, heartbeat
│   │   └── tasks/        #   discovery, qualification, research_again, indexing, contacts, sweeper, purge
│   ├── db/               # engine, ORM models, repositories
│   ├── clients/          # Tavily, embeddings, Qdrant, Redis, Hunter, host probe
│   ├── domain/           # enums & status machines, schemas, errors, policies, company size, prices
│   ├── utils/            # helpers: domains, block list, robots.txt, page picking, trimming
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
│   ├── deploy.sh         #   deploy to the production server, or roll back
│   ├── deploy_remote.sh  #   the server half of deploy.sh; not run by hand
│   ├── export_openapi.py #   regenerate / --check the OpenAPI snapshot
│   └── gate_boot.sh      #   live boot gate for the full stack
├── eval/                 # pre-outreach evaluation: labels.toml, research_answers.toml, README
├── docs/runbooks/        # managed cloud, OpenAI cutover, Gemini cutover, production server
├── tests/                # unit, integration (testcontainers), golden snapshots
├── docker-compose.yml    # migrate, api, worker, scheduler, ui (+ local-infra profile)
├── Dockerfile            # backend image (leadgen-app)
├── .env.example          # app settings template
├── compose.env.example   # Postgres container + Alembic DSN template
└── ui.env.example        # console auth template
```

## 4. Prerequisites & Environment Setup

### Runtime requirements

| Tool | Version | Used for |
|---|---|---|
| Python | 3.14+ | backend |
| [uv](https://docs.astral.sh/uv/) | current | dependency and venv management (`uv.lock`) |
| Node.js | `>=26.13 <27`, with npm | frontend |
| Docker & Docker Compose | Compose v2 with profiles | full stack, integration tests, boot gate |

You also need API keys for **Tavily** and for **OpenAI or an OpenAI-compatible
provider** such as Google Gemini (chat and embeddings). A **Hunter.io** key is
needed only if you turn on contacts.

### The three environment files

Each container reads only the files it needs. Copy the templates and replace
every placeholder. Never commit these files.

```bash
cp .env.example .env && cp compose.env.example compose.env && cp ui.env.example ui.env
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
are rejected.** Write `null` to unset an optional value; do not leave it empty.

```dotenv
# Required
LEADGEN_POSTGRES__DSN=postgresql+asyncpg://<user>:<password>@<pooler-host>/leadgen?ssl=require
LEADGEN_REDIS__URL=rediss://default:<password>@<host>:6379/0   # or redis://redis:6379/0 for the container
LEADGEN_TAVILY__API_KEY=<tavily-api-key>
LEADGEN_LLM__API_KEY=<openai-api-key>
LEADGEN_EMBEDDING__API_KEY=<openai-api-key>
LEADGEN_QDRANT__URL=https://<cluster>.cloud.qdrant.io:6333
LEADGEN_QDRANT__API_KEY=<qdrant-api-key>

# The API key is required by the console and in production
LEADGEN_API__API_KEY=<random-32+-chars>          # e.g. openssl rand -hex 32
LEADGEN_APP__ENVIRONMENT=production              # needs the API key and a Logfire token
LEADGEN_TELEMETRY__LOGFIRE_TOKEN=<logfire-token>
LEADGEN_SWEEPER__INTERVAL_MINUTES=30             # 1, 2, 5, 10, 15, 30 or 60
LEADGEN_BUDGET__TAVILY_DAILY=null                # credits per UTC day; null = no cap
LEADGEN_CONTACTS__ENABLED=false                  # true needs LEADGEN_CONTACTS__HUNTER_API_KEY
```

[`.env.example`](.env.example) is the annotated reference. It also covers worker
tuning, research limits, compliance lists and contact retention.

**Gemini as the chat model.** The base URL is required. Without it the key would
go to OpenAI, so the service refuses to start.

```dotenv
LEADGEN_LLM__MODEL=openai:gemini-helium
LEADGEN_LLM__BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
LEADGEN_LLM__API_KEY=<google-api-key>
LEADGEN_LLM__TEMPERATURE=null                    # must be null, as for every reasoning model
LEADGEN_LLM__REASONING_EFFORT=high               # minimal, low, medium, high or xhigh; never none
LEADGEN_LLM__REQUEST_TIMEOUT_S=300               # at least 240
```

A new embedding model also needs a new Qdrant collection. Follow
[`gemini_cutover.md`](docs/runbooks/gemini_cutover.md) for the order of the steps.

**Agent mode.** With `LEADGEN_RESEARCH__MODE=agent` the service starts only when:

- `LEADGEN_PIPELINE__HOST_PROBE` is `true` (the default);
- `LEADGEN_QUALIFICATION__PROMPT_VERSION` is `v2` or later;
- `LEADGEN_BUDGET__TAVILY_DAILY` is unset, `null`, or at least
  `LEADGEN_RESEARCH__MAX_CREDITS` (12 by default, 5 to 20).

`LEADGEN_RESEARCH__MODEL` gives the research its own model, with the key and
address of `LEADGEN_LLM__*`. Unset, it uses `LEADGEN_LLM__MODEL`.

### Code defaults and what production runs

| Setting | Code default | Production |
|---|---|---|
| Chat model (`LEADGEN_LLM__MODEL`) | `openai:gpt-4o-mini` | `openai:gemini-helium` |
| Effort (`LEADGEN_LLM__REASONING_EFFORT`) | unset | `high` |
| Embeddings (`LEADGEN_EMBEDDING__MODEL`, `LEADGEN_EMBEDDING__DIMENSION`) | `text-embedding-3-small`, 1536 | `gemini-embedding-2`, 1536 |
| Prompt (`LEADGEN_QUALIFICATION__PROMPT_VERSION`) | `v3` | `v5` |
| Research mode (`LEADGEN_RESEARCH__MODE`) | `pages` | `agent` |
| Research model (`LEADGEN_RESEARCH__MODEL`) | unset: same as the scoring | same as the scoring |
| Hunter contacts (`LEADGEN_CONTACTS__ENABLED`) | `false` | `true` |
| Sweeper (`LEADGEN_SWEEPER__INTERVAL_MINUTES`) | 5 | 30 |
| Postgres, Qdrant, Redis | none, must be set | Neon, Qdrant Cloud, Redis in a container on the server |

The defaults stay conservative on purpose. A new model, prompt or research mode
must pass the [evaluation](#pre-outreach-evaluation) before production uses it.

### `compose.env` and `ui.env`

`compose.env` always needs `ALEMBIC_DATABASE_URL`: the direct (non-pooler) host,
used only by migrations. Local mode also needs `POSTGRES_USER`, `POSTGRES_PASSWORD`
and `POSTGRES_DB`, with the same password as in `LEADGEN_POSTGRES__DSN`.

`ui.env` needs `UI_BASIC_AUTH_USER` (3 to 64 characters, no colon) and
`UI_BASIC_AUTH_PASSWORD` (24 characters or more). `UI_ALLOWED_ORIGINS` lists the
origins that may change data. The console won't start if a value is wrong. It
names the bad variable but never prints its value.

> **Compose-only variables.** `APP_ENV_FILE`, `INFRA_ENV_FILE` and `UI_ENV_FILE`
> point Compose at other files. Set them in your shell or with `--env-file`, never
> in `.env`. **Every** `docker compose` command needs `LEADGEN_API__API_KEY` set and
> a `ui.env` file present, because Compose reads both for the `ui` service.

### Managed-cloud requirements

| Service | Requirement |
|---|---|
| **Neon** (Postgres) | `LEADGEN_POSTGRES__DSN` uses the **pooler** host, `ALEMBIC_DATABASE_URL` the **direct** host. Both end in `?ssl=require`. Remove `sslmode` and `channel_binding` from Neon's copy-paste string: the service won't start with them. |
| **Redis** | Upstash: use `rediss://` and turn **eviction off**. Or run the Compose `redis` service on the same host, which keeps its data in a volume. |
| **Qdrant Cloud** | Keep the `:6333` port in the URL. Free clusters are suspended after a week without use and deleted after four. Rebuild from Postgres with `leadgen index reindex`. |

Cost models, sizing and the cutover checklist are in
[`managed_cloud.md`](docs/runbooks/managed_cloud.md).

## 5. Running the Stack

### Docker Compose: managed cloud (default)

Runs `migrate`, `api`, `worker`, `scheduler` and `ui` on your host, against
managed services:

```bash
docker compose up -d redis            # only if Redis runs in a container on this host
docker compose up -d --build
docker compose run --rm api leadgen preflight
docker compose ps
```

Expected result: `api`, `worker` and `ui` are healthy, `scheduler` is running,
and `preflight` prints `ok` for postgres, redis, embeddings, chat and qdrant. Then
open <http://127.0.0.1:3000> and sign in with the `ui.env` credentials.

| Service | Command | Notes |
|---|---|---|
| `migrate` | `alembic upgrade head` | Runs once. Every app service waits for it to finish successfully. |
| `api` | `uvicorn leadgen.main:create_app --factory` | `127.0.0.1:8000`. Health check is `/healthz`. |
| `worker` | `taskiq worker leadgen.workers.broker:broker --ack-type when_executed` | Health is based on a heartbeat file. Stop grace period is 60 s. |
| `scheduler` | `taskiq scheduler leadgen.workers.scheduler:scheduler` | **Run exactly one instance.** |
| `ui` | Next.js | `127.0.0.1:3000`. Read-only filesystem, all capabilities dropped. |

### Docker Compose: local infrastructure

`docker compose --profile local-infra up -d --build` starts Postgres 17, Redis 7
(append-only, `noeviction`) and Qdrant in containers too. Use the Compose hostnames `postgres`, `redis` and `qdrant`, as in `.env.example`.
Point `ALEMBIC_DATABASE_URL` at `postgres:5432`. `LEADGEN_QDRANT__API_KEY` must be
set, because the local Qdrant starts with it.

### Database migrations

Compose applies migrations through the `migrate` service. To run them yourself,
use `docker compose run --rm migrate`. On the host, set `ALEMBIC_DATABASE_URL` in
your shell and run `uv run alembic upgrade head`.

### Deploying

`scripts/deploy.sh` updates the production server from your machine:

```bash
bash scripts/deploy.sh               # deploy HEAD
bash scripts/deploy.sh --yes         # also apply new database migrations
bash scripts/deploy.sh --rollback    # return to the previous version
```

It deploys only from `main`, with no uncommitted changes to tracked files, and
only when `HEAD` equals `origin/main`. It uploads the committed files and never an
env file. Without `--yes` it stops before changing anything if the commit adds
migrations. At the end it waits for healthy services and runs `leadgen preflight`.

**Read the [rollback notes](docs/runbooks/gcp_vm.md#3-rollback) before you use
`--rollback`.** It brings back the previous `.env` too, it never downgrades the
database, and it refuses when the old version does not know the database's
migration. The first deploy and the settings of the script are in
[`gcp_vm.md`](docs/runbooks/gcp_vm.md).

### Live boot gate

`bash scripts/gate_boot.sh` starts a separate, throwaway Compose project
(`leadgen-gate`) with local infrastructure and fake provider keys. It checks that
every service becomes healthy, that `/readyz` returns `200`, that nothing restarts
within 60 s, and that the worker recovers from a Redis outage. It then removes the
project and its volumes. Ports `8000` and `3000` must be free.

### Local development (without containers for the app)

Run Postgres, Redis and Qdrant however you like and put the `localhost` DSNs and
URLs in `.env.local`. Their Compose services publish no ports: uncomment the
override for Postgres in `docker-compose.yml`, and add the same for the other two.

```bash
uv sync
uv run uvicorn leadgen.main:create_app --factory --reload                      # API
uv run taskiq worker leadgen.workers.broker:broker --ack-type when_executed    # worker
uv run taskiq scheduler leadgen.workers.scheduler:scheduler                    # scheduler, exactly one
```

To run the console with `npm run dev`, see
[`frontend/README.md`](frontend/README.md#local-development).

## 6. Operator CLI & Pre-Outreach Evaluation

The `leadgen` CLI reads the same `Settings` as the services. Run it on the host
with `uv run leadgen …`, or inside the stack with
`docker compose run --rm api leadgen …`. Exit codes are `0` for success, `1`
when the operation failed or was refused, and `2` for bad usage or
configuration. Output never contains contact data.

| Command | Purpose |
|---|---|
| `leadgen preflight [--skip-chat] [--only <name>]` | Checks Postgres, Redis, embeddings, chat and Qdrant against the current settings. It also checks the research model when that differs from the chat model. `--only` (repeatable) runs just `postgres`, `redis`, `embeddings`, `chat` or `qdrant`. Stores nothing, but makes a few small model requests. Every check must print `ok`. |
| `leadgen index status` | Lists collections with their recorded model, dimension, distance, host, point count, and `active` / `matches_settings` flags. |
| `leadgen index adopt --collection <name> --yes` | Records that an existing collection was built with the current settings. Never overwrites a recorded host. |
| `leadgen index reindex --target <name> --yes` | Embeds every indexed lead again from Postgres into another collection. Safe to rerun. Spends embedding tokens. |
| `leadgen index drop --collection <name> --confirm <name>` | Deletes a retired collection for good. Refuses the active one. |
| `leadgen budget show` | Shows today's (UTC) usage per meter. |
| `leadgen budget halt\|resume --meter <tavily\|llm\|hunter_search\|hunter_verify>` | Stops spending on a meter for the rest of today, or lifts that halt. |
| `leadgen contacts backfill [--run-id ID] [--min-score N] [--limit N] [--dry-run \| --yes]` | Starts Hunter searches for qualified leads that never had one. Skips possible duplicates. |
| `leadgen contacts purge [--dry-run]` | Deletes Hunter and website contacts older than the retention period. Also runs daily as `purge_contacts`. |
| `leadgen eval run --labels <file> [--category C] [--limit N] [--domain D ...] [--record PATH [--force] \| --replay PATH[@SHA256] ...] [--dump-rejections DIR]` | Runs the evaluation (below). `--record` saves the evidence, and `--force` lets it overwrite a file. `--replay` (repeatable) judges saved evidence again and spends only LLM tokens. `--dump-rejections` writes one file per rejected answer. |
| `leadgen eval compare <report> <report> [<report> ...]` | Counts how often verdicts differ between reports on the same evidence. Free. |
| `leadgen eval research --replay PATH[@SHA256] [...] [--labels <file>] [--answers <file>]` | Compares a recorded agent research with the answers in `eval/research_answers.toml`. Free. |

### Pre-outreach evaluation

> **`leadgen eval run` runs the real pipeline and spends Tavily and LLM
> credits.** It is a deliberate **pre-outreach gate**, not a CI step. Do not use
> lead scores for outreach until a full run over reviewed cases returns `PASS`.

```bash
docker compose run --rm -v ./eval:/eval:ro api \
  leadgen eval run --labels /eval/labels.toml > eval-report.json
```

- It judges the labelled domains in `eval/labels.toml` and writes **nothing** to
  Postgres or Qdrant. Stdout is one JSON document. Exit code `0` means `PASS`;
  `FAIL` and `INCOMPLETE` exit non-zero.
- Any unreviewed case, any subset (`--category`, `--limit`, `--domain`), any
  provider error, or going over the cost guard makes the verdict `INCOMPLETE`.
  One answer per run that fails the quote check after all retries is tolerated.
- The criteria P1–P9 cover identity checks, recall (≥ 0.70), precision (≥ 0.80),
  directories and placeholder sites, first-party quotes (≥ 90%), company names,
  companies of the wrong kind, and companies that are visibly too big.
  Cases in `closed_to_us` (sites that refuse us or do not answer) count in none.

The labels schema, the review process, recording and replaying, and the details of
every criterion are in [`eval/README.md`](eval/README.md).

## 7. Testing & Quality Gates

```bash
uv run pytest tests/unit                          # fast, no infrastructure
uv run pytest tests/unit/test_policies.py::<test> # a single test
uv run pytest tests/integration                   # testcontainers: Postgres, Redis, Qdrant (needs Docker)
uv run ruff check . && uv run ruff format .       # lint (incl. bandit security rules) and format
uv run mypy                                       # strict, over src/ and tests/

cd frontend
npm run typecheck && npm run lint && npm run test && npm run build
npm run check:bundle                              # fails if server secrets leak into the client bundle
npx vitest run tests/bff/csrf.test.ts             # a single test file
```

pytest runs with `asyncio_mode=auto` and treats `DeprecationWarning` as an error.

### API contract snapshot

The console's zod response schemas are tested against a checked-in OpenAPI
snapshot. **After any API schema or route change**, run
`uv run python scripts/export_openapi.py` (`--check` only verifies). Otherwise
`tests/unit/test_openapi_snapshot.py` fails.

### Release checks

| Gate | Command | When |
|---|---|---|
| Unit tests, lint, types | `pytest tests/unit`, `ruff check`, `mypy`, frontend checks | Every change |
| Integration tests | `pytest tests/integration` | Before merging changes to persistence, queue or index code |
| Boot gate | `bash scripts/gate_boot.sh` | Before deploying a new image |
| Managed cutover checklist | [`managed_cloud.md`](docs/runbooks/managed_cloud.md#cutover-checklist) | When standing up or migrating an environment |
| Evaluation | `leadgen eval run` | Before a new model, prompt or research mode, and before using scores for outreach (spends credits) |

## 8. Runbooks & Reference Docs

| Document | Covers |
|---|---|
| [`docs/runbooks/gcp_vm.md`](docs/runbooks/gcp_vm.md) | The production server: first deploy, updates, rollback, the console tunnel, stopping and starting it. |
| [`docs/runbooks/managed_cloud.md`](docs/runbooks/managed_cloud.md) | Neon, Upstash and Qdrant Cloud: setup, cost models, managed and local modes, the cutover checklist. |
| [`docs/runbooks/gemini_cutover.md`](docs/runbooks/gemini_cutover.md) | Moving chat and embeddings to Google Gemini: checks before the deploy, switching each one, reading the logs, going back. |
| [`docs/runbooks/openai_cutover.md`](docs/runbooks/openai_cutover.md) | Moving chat and embeddings to the official OpenAI API: adopting the old collection, reindexing, switching, rollback. |
| [`eval/README.md`](eval/README.md) | The evaluation suite: running it, the labels file, the review process, pass criteria and the cost guard. |
| [`frontend/README.md`](frontend/README.md) | Console environment rules, remote access through Tailscale or Cloudflare Access, and local development. |
| [`.env.example`](.env.example) · [`compose.env.example`](compose.env.example) · [`ui.env.example`](ui.env.example) | Annotated configuration templates. |
| [`CLAUDE.md`](CLAUDE.md) | Contributor and agent conventions enforced by tests and lint. |
