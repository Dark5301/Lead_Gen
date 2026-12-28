# Runbook: the GCP VM

The production stack runs on one Ubuntu 24.04 VM, `leadgen-vm`, in zone
`asia-south1-a`. It has no public SSH: every connection goes through IAP
(`--tunnel-through-iap`). Postgres and Qdrant are managed services (see
[`managed_cloud.md`](managed_cloud.md)); Redis runs in Compose on the VM and
keeps its data in the Docker volume `lead_gen_redis_data`.

On the VM:

| Path | What it is |
|---|---|
| `~/Lead_Gen` | the running version |
| `~/Lead_Gen/.env`, `compose.env`, `ui.env` | the secrets, mode 600. Edited only on the VM |
| `~/Lead_Gen/DEPLOYED_COMMIT` | the commit that `deploy.sh` last put live |
| `~/Lead_Gen.prev` | the version before it, kept for `--rollback` |

Rules that keep the data safe:

- The Compose project name is always `lead_gen` (`docker compose -p lead_gen`).
  Another name would start a new, empty Redis volume.
- Never `docker compose down -v`, never `docker volume rm`, never
  `docker image prune -a`.
- Never `--profile local-infra` on the VM: Postgres and Qdrant are managed.
  Redis is started by naming it (`docker compose -p lead_gen up -d redis`).
- Never copy the env files off the VM, and never print them
  (`cat`, `docker compose config` both print secrets).

## Settings for `scripts/deploy.sh`

Read from your shell's environment. None of them has a `LEADGEN_` prefix: the
app refuses unknown `LEADGEN_*` variables, so never put these in `.env`.

| Variable | Default |
|---|---|
| `DEPLOY_VM` | `leadgen-vm` |
| `DEPLOY_ZONE` | `asia-south1-a` |
| `DEPLOY_USER` | the part before `@` of `gcloud config get-value account` |

You need `gcloud` logged in (`gcloud auth login`) with IAP tunnel and
Compute OS Login (or SSH key) access to the VM.

## 1. First deploy

`deploy.sh` refuses to run until `~/Lead_Gen` exists with the three env files.

1. Open a shell on the VM:

   ```bash
   gcloud compute ssh <user>@leadgen-vm --zone asia-south1-a --tunnel-through-iap
   ```

2. Install Docker Engine with the Compose plugin (Docker's apt repository) and
   add your user to the `docker` group. Log out and back in.
3. Create the folder and the three env files, and lock them down:

   ```bash
   mkdir -p ~/Lead_Gen && cd ~/Lead_Gen
   nano .env          # LEADGEN_* only; see managed_cloud.md
   nano compose.env   # ALEMBIC_DATABASE_URL (direct Neon host)
   nano ui.env        # console Basic Auth and origin
   chmod 600 .env compose.env ui.env
   ```

   On the VM, Redis runs in Compose: `LEADGEN_REDIS__URL=redis://redis:6379/0`.
4. Leave the VM. On your machine, on an up-to-date `main`:

   ```bash
   bash scripts/deploy.sh --yes
   ```

   `--yes` is needed because every migration is new to an empty folder.

## 2. Update

On your machine, with `main` pushed and checked out, and no changes to tracked
files (untracked files are ignored; they are never uploaded):

```bash
git checkout main && git pull
bash scripts/deploy.sh
```

What it does:

1. Checks: you are on `main`, tracked files are clean, and `HEAD` equals
   `origin/main` after a fetch. It prints the commit.
2. Uploads `git archive HEAD`: never the working tree, never an env file.
3. On the VM, under a lock so two deploys cannot overlap:
   1. Unpacks into a fresh `~/Lead_Gen.next` and copies the three env files in
      from `~/Lead_Gen` (on the VM; mode 600 kept).
   2. If the commit adds files under `migrations/versions/`, it lists them,
      deletes `~/Lead_Gen.next` and stops without changing anything. Read the
      migrations, then run `bash scripts/deploy.sh --yes`.
   3. Builds the new images while the old version keeps serving. The old
      images are tagged `:prev` first. A failed build leaves everything as it was.
   4. Moves `~/Lead_Gen` to `~/Lead_Gen.prev` and `~/Lead_Gen.next` to
      `~/Lead_Gen`. Files deleted from the repo are therefore gone on the VM.
   5. Starts Redis, then everything; `migrate` runs before the app services.
   6. Waits up to 5 minutes for `migrate` to finish and for `api`, `worker`,
      `scheduler` and `ui` to be healthy, then runs `leadgen preflight` and
      `docker compose ps`.
   7. Writes `~/Lead_Gen/DEPLOYED_COMMIT`, removes dangling images
      (`docker image prune -f`) and prints the disk usage (`df -h /`).

Any failure exits non-zero with a message saying what failed. If the failure
came after step 4, the new version is in place but not healthy: read the logs
(below) and either fix forward or roll back.

`deploy.sh` exits `0` only when the new version is live, healthy and passed
preflight.

### Before deploying LG-016: the Tavily cap

The numbers in this section are for LG-016. Since LG-020 the value is 150, see below.

`LEADGEN_BUDGET__TAVILY_DAILY` now counts Tavily **credits** per UTC day, not
searches. One company costs at most 5 credits and discovery at most 20 per run, so
a run of 20 companies needs up to 120. With the old value of 60 a run can stop
halfway and wait for the next UTC day.

On the VM, before running `deploy.sh`, set this in `~/Lead_Gen/.env` (the deploy
carries the file over):

```dotenv
LEADGEN_BUDGET__TAVILY_DAILY=120
```

Nothing else has to change. `LEADGEN_PIPELINE__ENRICHMENT_QUERIES_PER_DOMAIN` may
stay; it is ignored.

| Call | Credits |
|---|---|
| Discovery search, fallback search (basic) | 1 |
| Map | 1 per 10 URLs, rounded up; 0 if it fails |
| Extract (basic) | 1 per 5 pages fetched, rounded up; 0 if none |

New failure types on leads (neither counts as an identity failure):

- `SiteUnreachable`: the site did not answer and Tavily found no pages about it.
- `NoEvidence`: the site answered, or was not probed, but nothing readable was found.

A refused Tavily account (bad key, or the plan's credits are used up) fails the
lead with `UpstreamError` instead of scoring it on the homepage alone. Those leads
stay failed after a top-up until an operator resets them.

After deploying, record the evaluation again before trusting scores for outreach:
old snapshots are refused, and a full recording costs at most about 165 credits
(`eval/README.md`).

### LG-017: switching to prompt v5

Do this in two steps, never in one:

1. **Deploy the code** with the prompt version unchanged. It adds migration `0007`, one
   empty column on `leads`, so `deploy.sh` lists it and needs `--yes`. From now on new
   runs skip the built-in block list, use discovery prompt v3 and mark possible
   duplicates, whatever the qualification prompt.
2. **Switch the prompt**, only after v5 returned `PASS` three times (`eval/README.md`,
   "LG-017 v5"). In `~/Lead_Gen/.env` on the VM set

   ```dotenv
   LEADGEN_QUALIFICATION__PROMPT_VERSION=v5
   ```

   and recreate the services that read it:

   ```bash
   cd ~/Lead_Gen && docker compose -p lead_gen up -d api worker scheduler
   ```

**Going back.** Once v5 leads are stored, set the prompt version back to `v4` and recreate
the services the same way. Do not roll the code back: older code cannot read v5 rows, so
lists and lead pages would fail. Leads already judged by v5 keep their verdict.

Old leads are neither re-scored nor marked as duplicates. They can be the original of a
new duplicate.

### LG-017-F1: discovery filter, no company size

There is no migration and no new setting. Deploy the API and the console together, as
`deploy.sh` does: the old console cannot read the new run list. A request that still
sends `company_size` gets a `422`; stored runs keep loading.

Each search round of a sector run now makes one more LLM request, so at most 4 more per
run (12 if every answer has to be retried). They count toward
`LEADGEN_BUDGET__LLM_REQUESTS_DAILY`. Tavily credits per run do not go up.

After the first sector run, read the worker log:

```bash
cd ~/Lead_Gen && docker compose -p lead_gen logs worker | grep -E "discovery (filter|candidate)|sector discovery"
```

- `discovery candidate dropped ... domain=... reason=...`: one line per dropped domain.
  Look through them. A good company in this list is worth reporting.
- `sector discovery ... dropped_kind= dropped_region= filter_failed=`: the summary.
- `discovery filter skipped ... reason=...` (warning): the filter did not work in that
  round and every domain was kept. The reason is `budget`, `redis`, `no_agent` or an error
  type. If `filter_failed` equals the number of rounds, the filter never worked.

Every contact search now looks for the decision makers of a small business, also for leads
of older runs.

### LG-018: switching to Gemini

Follow [`gemini_cutover.md`](gemini_cutover.md). Its first step is a check of `.env`
**before** this version is deployed, whether or not you switch the model.

### LG-020: the research agent and "Research again"

Two steps, never in one: first the code with today's research, then the switch.

**Before deploying**, check `.env` on the VM. Each command prints one number and no value,
and each must print `0`:

```bash
# Older, shorter time limits: the new version would refuse to start.
grep -ciE 'stream_idle_timeout_s|enriching_stale_s|run_stale_s' ~/Lead_Gen/.env
# Fewer than ten model slots: ten companies would wait for each other.
grep -ciE '^LEADGEN_LLM__MAX_CONCURRENCY=[1-9][[:space:]]*$' ~/Lead_Gen/.env
```

What to do about another number is in [`gemini_cutover.md`](gemini_cutover.md), section 1.

**1. Deploy the code**, when no run is active.

1. In `~/Lead_Gen/.env` on the VM, set the daily Tavily credits. Do **not** set any
   `LEADGEN_RESEARCH__` line yet: without one the research stays as it is (`pages`).

   ```dotenv
   LEADGEN_BUDGET__TAVILY_DAILY=150
   ```

2. Run `bash scripts/deploy.sh --yes`. The `--yes` is for migration `0008`: the new table
   `lead_research` and five columns on `leads`. It changes no stored lead.

New at once, in both modes: a run holds at most 10 companies, every lead page has "Research
again", and the budgets in the console show dollars per model and what is left at Tavily and
Hunter. Stored runs with 20 companies still load.

**2. Switch to the agent**, only after the evaluation has passed (`eval/README.md`,
"LG-020 the research agent").

1. Set these lines in `~/Lead_Gen/.env`:

   ```dotenv
   LEADGEN_RESEARCH__MODE=agent
   # Only if the evaluation passed with this model too:
   # LEADGEN_RESEARCH__MODEL=openai:gemini-4-neon
   ```

   `LEADGEN_RESEARCH__MODEL` uses the key and address of `LEADGEN_LLM__*`. Without it the
   agent runs on `LEADGEN_LLM__MODEL`. `LEADGEN_RESEARCH__MAX_CREDITS` is 12 (5 to 20).

2. Test the models with the new lines, while the services still use the old ones:

   ```bash
   cd ~/Lead_Gen
   docker compose -p lead_gen run --rm --no-deps -T api leadgen preflight --only chat
   ```

   With a model of its own for research there are two `ok` lines. This is also the first
   proof that our Google key may use `gemini-4-neon`.

3. `docker compose -p lead_gen up -d api worker scheduler`

From now on `robots.txt` is read first, and a site that refuses us fails as `SiteRefused`
("Site refused, check by hand") instead of being read through Tavily.

One company costs at most 12 credits, so a run of ten costs at most 120 plus its
discovery. Little is left of 150 for "Research again" that day: a company then waits and
starts by itself after the reset at 00:00 UTC. Credits are checked before a company starts,
not reserved, so ten starting together can pass the cap by at most 108.

After the first run, compare the credits in the console with Tavily's own page. Tavily does
not say whether a search that returns whole pages costs more; we count the larger of its
reported number and our own rule.

## 3. Rollback

```bash
bash scripts/deploy.sh --rollback
```

It swaps `~/Lead_Gen.prev` back into place (the current version becomes
`.prev`), puts the `:prev` images back (or rebuilds them if they are gone),
starts Redis and then everything, and runs preflight. It needs no clean tree
and no particular branch, because it uploads nothing.

It refuses when the database is at a migration the previous version does not
contain: that version's code may not work with the newer schema, and the
script never downgrades the database. In that case fix forward with a new
commit, or downgrade deliberately by hand first:

```bash
cd ~/Lead_Gen && docker compose -p lead_gen run --rm --no-deps migrate alembic downgrade <revision>
```

Only one step back is kept. Running `--rollback` twice returns to the version
you rolled back from, except across migration `0008` (below).

### Going back from LG-020

**The research only.** Set `LEADGEN_RESEARCH__MODE=pages` in `~/Lead_Gen/.env`, or delete
the line, and run `docker compose -p lead_gen up -d api worker scheduler`. Nothing else is
needed, and this is the normal way.

**The code too.** Migration `0008` stays in the database: the old code does not see the
new table and columns, and no data is lost. Only the recorded number has to change, or the
rollback refuses. With the new version **still in place**, and no run active:

1. On the VM:

   ```bash
   cd ~/Lead_Gen
   docker compose -p lead_gen run --rm --no-deps -T migrate alembic stamp 0007
   ```

2. On your machine:

   ```bash
   bash scripts/deploy.sh --rollback
   ```

It also brings back the `.env` from before the deploy. The old code refuses every
`LEADGEN_RESEARCH__MODE`, `__MODEL` and `__MAX_CREDITS` line; when you deploy an older
commit instead of using `--rollback`, delete them first.

**Forward again.** Do not use a second `--rollback`: its migration would try to create the
table again and fail. Put the number back with the new version's own migration files, which
the rollback left in `~/Lead_Gen.prev`, and deploy as usual **right after it**:

1. On the VM:

   ```bash
   ls ~/Lead_Gen.prev/migrations/versions/0008_lead_research.py
   cd ~/Lead_Gen
   docker compose -p lead_gen run --rm --no-deps -T \
     -v ~/Lead_Gen.prev/migrations:/app/migrations:ro migrate alembic stamp 0008
   ```

   If `ls` finds no file, another deploy has replaced that folder: stop and ask the
   Architect.

2. On your machine:

   ```bash
   bash scripts/deploy.sh --yes
   ```

3. Set the `LEADGEN_RESEARCH__` lines again; the restored `.env` does not have them.

If that deploy fails before it switches folders, run the command of step 1 again with
`0007`, so that the database matches the running version.

## 4. The console

The UI listens on the VM's `127.0.0.1:3000` only. Open a tunnel and leave it
running:

```bash
gcloud compute ssh <user>@leadgen-vm --zone asia-south1-a --tunnel-through-iap -- -N -L 3000:127.0.0.1:3000
```

Then browse to <http://localhost:3000> and log in with the Basic Auth from
`ui.env`. Use `-L 8000:127.0.0.1:8000` the same way for the API.

## 5. Stopping and starting the VM

Stopping the VM stops the compute bill (the disk is still billed):

```bash
gcloud compute instances stop leadgen-vm --zone asia-south1-a
gcloud compute instances start leadgen-vm --zone asia-south1-a
```

Every service has `restart: unless-stopped`, so the stack and Redis come back
with Docker after a start. Runs that were in flight are picked up by the
sweeper. To check after a start:

```bash
gcloud compute ssh <user>@leadgen-vm --zone asia-south1-a --tunnel-through-iap \
  --command 'cd ~/Lead_Gen && docker compose -p lead_gen ps && cat DEPLOYED_COMMIT'
```

## 6. Looking around

On the VM, from `~/Lead_Gen`:

```bash
docker compose -p lead_gen ps -a
docker compose -p lead_gen logs --tail 200 api worker scheduler
docker compose -p lead_gen logs migrate
docker compose -p lead_gen run --rm --no-deps -T api leadgen preflight
```
