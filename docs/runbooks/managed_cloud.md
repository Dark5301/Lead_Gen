# Runbook: run on managed cloud services

Runs the stack against Neon (Postgres), Upstash (Redis) and Qdrant Cloud, with
only `migrate`, `api`, `worker`, `scheduler` and `ui` on your own host. The same
files also run everything locally (section 5).

All commands run from the project folder. Environment files:

| File | Holds |
|---|---|
| `.env` | `LEADGEN_*` settings only |
| `compose.env` | `ALEMBIC_DATABASE_URL` (always); `POSTGRES_*` only for local mode |
| `ui.env` | the console's Basic Auth and origin settings |

`APP_ENV_FILE`, `INFRA_ENV_FILE` and `UI_ENV_FILE` can point Compose at other
files. Never put them in `.env`, and never give them a `LEADGEN_` prefix.

## 1. Neon

1. Create a database `leadgen` per environment, owned by the role in the DSN.
2. `LEADGEN_POSTGRES__DSN` uses the **pooler** host, and `ALEMBIC_DATABASE_URL`
   (in `compose.env`) uses the **direct** host. Both end with `?ssl=require`.
   Never use `sslmode` or `channel_binding`: asyncpg does not take them, and the
   service refuses to start with them. Neon's copy-paste string may include
   them, so remove them.
3. Cap autoscaling at 0.25 to 0.5 CU.
4. Set `LEADGEN_SWEEPER__INTERVAL_MINUTES=30` (60 is also allowed).

Cost model. Neon suspends compute after 5 minutes without active queries. Nothing
else polls Postgres: the scheduler never touches it, the contact purge runs once
a day, and pools only ping on checkout. With the sweeper every 30 minutes the
database wakes about 48 times a day for about 5 minutes each. At 0.25 CU that is
about 1 CU-hour a day, or about 30 CU-hours a month: inside the Free allowance,
or about USD 3 on Launch. At a 60-minute interval it is about half of that.
An open console keeps the database awake while a tab is visible, because the UI
polls `/readyz` every 15 seconds. That is accepted.

## 2. Upstash

1. Create the database pay-as-you-go. Set a budget cap. Turn eviction **off**.
2. Put it in the region closest to your host.
3. `LEADGEN_REDIS__URL=rediss://default:<password>@<host>:6379/0`. The `rediss`
   scheme is required for TLS.
4. Delete the keys from before LG-013, which are no longer read:

   ```bash
   redis-cli -u "$LEADGEN_REDIS__URL" --scan --pattern 'leadgen:schedules:*' \
     | xargs -r -n 100 redis-cli -u "$LEADGEN_REDIS__URL" del
   ```

   Retries that were scheduled in those keys are lost. That is safe: the sweeper
   re-kicks every stale row.

Cost model. With no leads in flight and the sweeper every 30 minutes, Redis sees
about 12 commands a minute: 6 from the worker's blocking stream read, 1 from the
heartbeat ping, 5 from the scheduler refresh and 0.4 from the sweeper. That is
about 18,000 commands a day, or about 0.54 million in 30 days. At USD 0.20 per
100,000 commands that is about USD 1.1 a month idle. Check the real figure in
the Upstash console (step 3 of the cutover checklist below).

## 3. Qdrant Cloud

1. Create a cluster and an API key.
2. `LEADGEN_QDRANT__URL=https://<cluster>.cloud.qdrant.io:6333` (keep the port)
   and `LEADGEN_QDRANT__API_KEY=<key>`.
3. Use a fresh collection name, for example `qualified_leads_te3s_1536`.

Risk. A free cluster is suspended after one week without use and deleted after
four. Postgres is the source of truth, so the index is always rebuildable:

```bash
docker compose run --rm api leadgen index reindex --target <collection> --yes
```

Do not add keep-alive traffic to avoid the suspension.

## 4. Managed mode

```bash
docker compose up -d --build
docker compose run --rm api leadgen preflight
docker compose ps
```

- `docker compose ps` lists no postgres, redis or qdrant containers. `api`,
  `worker` and `ui` are healthy and `scheduler` is running.
- `preflight` reports `ok` for postgres, redis, embeddings, chat and qdrant, and
  the embeddings line shows the host of the configured provider as
  `embedding_host=` (`api.openai.com` only for OpenAI).
- The worker's health check reads a heartbeat file. After 5 failed Redis pings in
  a row the worker stops itself and Docker restarts it.

## 5. Local mode

Starts Postgres, Redis and Qdrant in containers as well:

```bash
docker compose --profile local-infra up -d --build
```

`compose.env` then also needs `POSTGRES_USER`, `POSTGRES_PASSWORD` and
`POSTGRES_DB`, and `LEADGEN_QDRANT__API_KEY` must be set because the local
Qdrant is started with it.

## 6. Upgrade from LG-012

1. Build and apply migrations, which adds migration `0005`:

   ```bash
   docker compose build
   docker compose run --rm migrate
   ```

2. Stamp the embedding host on every existing collection. Until then the service
   refuses to start against it with `host_unrecorded`:

   ```bash
   docker compose run --rm api leadgen index status
   docker compose run --rm api leadgen index adopt --collection <name> --yes
   ```

   `adopt` only stamps a collection whose model, dimension and distance already
   match the settings. It never overwrites a recorded host.
3. Delete the old schedule keys (section 2, step 4).
4. Check `.env.example` for the new settings: `LEADGEN_QUALIFICATION__PROMPT_VERSION`
   now defaults to `v2` (new leads are stored with cited quotes; existing `v1` rows
   still read), and `LEADGEN_PIPELINE__HOST_PROBE` defaults to `true`.
5. `docker compose up -d`. Expect the sweeper to re-kick in-flight work within
   its next two runs.

## Cutover checklist

Run in order and stop at the first failure.

1. **Provision** Neon, Upstash and Qdrant Cloud as above.
2. **Configure** `.env`, `compose.env` and `ui.env`. Use
   `LEADGEN_APP__ENVIRONMENT=staging`, or `production` with a Logfire token.
3. **Boot** in managed mode (section 4). Then wait 60 idle minutes: the Neon
   console shows the compute Idle between sweeps, the Upstash daily command count
   is on track for about 20,000 or fewer, and there are no `ConnectionError`
   bursts in the worker or scheduler logs after idle periods. Bursts are a
   defect: record them.
4. **Qualification.** Seed a run with 3 known-good first-party domains plus
   `companyname.com`. Expect `companyname.com` to end `FAILED` with
   `DomainRedirected` and no Tavily spend. Expect at least one good domain to
   reach `QUALIFIED` then `INDEXED`, with quote links and First-party badges in
   the dossier, a semantic search that finds it, and `leadgen index status`
   showing the collection with its host and point count.
5. **CSV export** has lead columns only and no contact data.
6. **Hunter free tier.** Set `LEADGEN_CONTACTS__ENABLED=true`,
   `LEADGEN_CONTACTS__CANDIDATE_LIMIT=3`, `LEADGEN_CONTACTS__MAX_CONTACTS_PER_LEAD=2`,
   `LEADGEN_CONTACTS__VERIFY_TOP_N=1`, `LEADGEN_BUDGET__HUNTER_SEARCH_DAILY=9`
   (at least `ceil(candidate_limit / 10)`) and `LEADGEN_BUDGET__HUNTER_VERIFY_DAILY=2`, then
   `docker compose up -d`. Request contacts on one qualified lead. Hunter's
   dashboard credits used must equal the `hunter_search` meter plus 0.5 per
   verification, where one search costs 1 credit per 1-10 emails returned (0 for
   a free repeat search in the same billing period).
   Delete one contact, request again, and confirm it does not return.
7. **Recovery drills.** `docker compose restart worker`: no stuck leads after two
   sweeper cycles. `docker compose kill -s SIGKILL worker`: the container
   restarts and its health turns healthy.
8. **Remote access.** Reach `:3000` through Tailscale or Cloudflare Access, add
   the origin to `UI_ALLOWED_ORIGINS`, and confirm: no Basic Auth gives 401, a
   POST from a foreign origin gives 403 `csrf`, and `:8000` is unreachable from
   the tailnet and the internet.
9. **Manual UI review.** Light theme, narrow-screen rail, reduced motion. A
   keyboard-only path through runs, launch, lead dossier, quote link and
   contacts. axe DevTools shows no critical issues on runs, leads and the dossier.
10. **Evaluation.** Review `eval/labels.toml` and set `reviewed = true` on every
    case you confirm. `leadgen eval run` must return PASS before you use scores
    for outreach (see `eval/README.md`).
11. **Backups (manual).** Note Neon's point-in-time restore window. A
    `leadgen index reindex` against a scratch collection must complete.

## Operational notes (A1)

- **`/readyz`.** A red `/readyz` logs `readyz failed: <ExceptionType>` at
  WARNING. On slow links set `LEADGEN_API__READY_TIMEOUT_S=5`; the default of 2
  is right on a VPS.
- **`migrate` and DNS.** Every `docker compose up` runs `migrate` again. A DNS
  blip during it (exit 1) blocks `api`, `worker`, `scheduler` and `ui`: run
  `docker compose up -d` again. Do not add `restart:` to `migrate`, which breaks
  `service_completed_successfully`.
- **Docker DNS override.** A DNS override set on the Docker daemon of a local
  machine is local only. Do not copy it to the VPS.
- **Tavily budget.** The `tavily` meter and `LEADGEN_BUDGET__TAVILY_DAILY` count
  credits per UTC day, rounded up per call, so the meter can read slightly higher
  than Tavily's dashboard but never lower for the calls that succeeded. A company
  costs at most 5 credits in `pages` mode (`docs/runbooks/gcp_vm.md`, "Before
  deploying LG-016"), and at most `LEADGEN_RESEARCH__MAX_CREDITS` (12 by default)
  in `agent` mode.
- **Hunter budget reconciliation.** `hunter_search` counts credits, so
  `dU == dH + 0.5 * C` holds: `dU` is the change in credits used on Hunter's
  dashboard, `dH` the change in the `hunter_search` meter and `C` the number of
  verifications.
