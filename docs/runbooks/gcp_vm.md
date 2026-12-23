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
you rolled back from.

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
