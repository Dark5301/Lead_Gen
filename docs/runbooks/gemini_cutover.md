# Runbook: switch the AI to Google's Gemini API

Moves the chat model, and later the embeddings, to Google's OpenAI-compatible
address. The order matters: new code first, chat model second, embeddings last.
Each step can be undone with a settings change.

Do steps 3 and 4 only after Gemini won the evaluation (`eval/README.md`,
"LG-018 Gemini").

Run everything on the VM, from `~/Lead_Gen`, unless a step says otherwise
([`gcp_vm.md`](gcp_vm.md) shows how to open a shell there). Three rules:

- Never print an env file (`cat`, `docker compose config`). The checks below print
  counts and names only.
- Type keys only into `nano`, never on a command line.
- `docker compose restart` does **not** read a changed `.env`. Always use `up -d`.

## 1. Before deploying: check the time limits and the model slots

The new code gives slow models more time and refuses to start when the server's
`.env` holds an older, shorter limit. This prints one number and no value:

```bash
grep -ciE 'stream_idle_timeout_s|enriching_stale_s|run_stale_s' ~/Lead_Gen/.env
```

It must print `0`: the server then uses the new defaults. **For anything else, stop
and ask the Architect.** The rules behind it, since LG-020: `stream_idle_timeout_s` must
be over 2700, `enriching_stale_s` at least 5400, and `run_stale_s` must stay over 1200,
which the code does not check.

The second check prints a number too, and no value:

```bash
grep -ciE '^LEADGEN_LLM__MAX_CONCURRENCY=[1-9][[:space:]]*$' ~/Lead_Gen/.env
```

It must print `0`: ten companies are researched at once, and with fewer than ten model
slots they wait for each other until their time runs out. If it prints `1`, set the
variable to 10 with `nano`, or delete the line.

Deploy when no run is active. Work that a restart interrupts continues by itself, but
only after 30 to 90 minutes.

## 2. Deploy, still with the old model

On your machine, with `main` pushed and checked out:

```bash
bash scripts/deploy.sh
```

Change no model setting yet. There is no migration. The last lines must show
`ok    chat: ... tool_call=ok retry=ok`: preflight now also makes the model redo one
answer. Do one sector run and check that it finishes as before.

## 3. Switch the chat model

1. Back up `.env`. The copy goes **outside** `~/Lead_Gen`, because every deploy
   replaces that folder:

   ```bash
   install -m 600 ~/Lead_Gen/.env ~/env.before-gemini
   ```

2. See which model settings the file has. This prints names only:

   ```bash
   grep -oE '^LEADGEN_(LLM|EMBEDDING|QDRANT)[A-Z_]*' ~/Lead_Gen/.env
   ```

   If it prints a bare `LEADGEN_LLM`, the settings are written as JSON: stop and ask
   the Architect.

3. Open the file with `nano ~/Lead_Gen/.env` and set these lines. Change a line that
   exists instead of adding a second one. Leave the embedding and Qdrant lines alone.

   ```dotenv
   LEADGEN_LLM__MODEL=openai:gemini-helium
   LEADGEN_LLM__BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
   LEADGEN_LLM__API_KEY=<the Google key>
   LEADGEN_LLM__TEMPERATURE=null
   LEADGEN_LLM__REASONING_EFFORT=<the level that won the evaluation: high or xhigh>
   LEADGEN_LLM__REQUEST_TIMEOUT_S=300
   LEADGEN_LLM__MAX_CONCURRENCY=10
   ```

4. Test the new lines while the running services still use the old ones:

   ```bash
   cd ~/Lead_Gen
   docker compose -p lead_gen run --rm --no-deps -T api leadgen preflight --only chat
   ```

   It must end in `tool_call=ok retry=ok`. If it does not, put the backup back
   (section 5) and stop. `configuration error` names the line that is wrong.

5. Load the new settings and check everything:

   ```bash
   docker compose -p lead_gen up -d api worker scheduler
   docker compose -p lead_gen run --rm --no-deps -T api leadgen preflight
   ```

   The first two lines start with `host`. After them, every check must print `ok`.

6. Do **one** sector run in the console, wait until it is finished, then read the log:

   ```bash
   docker compose -p lead_gen logs --since 2h worker | grep -E \
     "sector discovery|discovery filter skipped|site people skipped|site contacts|stage failed|qualification completed"
   ```

   | Line | Meaning |
   |---|---|
   | `qualification completed ... status=` | One per company. This is what you want to see. |
   | `sector discovery ... filter_failed=0` | The filter worked in every round. |
   | `discovery filter skipped ... reason=TimeoutError` | Gemini thought for longer than 150 s. Every domain of that round was kept, so the run costs more. |
   | `site people skipped error_type=TimeoutError` | It thought for longer than 180 s. That lead has no people from its website. |
   | `site people skipped error_type=UpstreamError` | The request failed or was refused. |
   | `stage failed ... retryable=True` | It is tried again by itself. |
   | `stage failed ... retryable=False` | That company or run has failed. |

   One or two skipped lines are fine. If most rounds or leads are skipped, or a stage
   fails for good more than once, go back (section 5) and tell the Architect.

The embeddings still use the old provider after this step, so its account must stay
open and funded until step 4 is done.

## 4. Switch the embeddings

Only after a good run in step 3. Vectors of two models must never share a collection,
so the leads are embedded again into a new one, `leads_gemini_embedding_2_1536`. The
old collection is not touched and stays for going back.

The work is done with a **copy** of `.env`, so exactly what was tested goes live.

1. Back up again, and make the working copy:

   ```bash
   install -m 600 ~/Lead_Gen/.env ~/env.before-gemini-embeddings
   install -m 600 ~/Lead_Gen/.env ~/env.new
   ```

2. Open `nano ~/env.new` and set these lines together:

   ```dotenv
   LEADGEN_EMBEDDING__MODEL=gemini-embedding-2
   LEADGEN_EMBEDDING__DIMENSION=1536
   LEADGEN_EMBEDDING__BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
   LEADGEN_EMBEDDING__API_KEY=<the Google key>
   LEADGEN_QDRANT__COLLECTION_NAME=leads_gemini_embedding_2_1536
   ```

3. Stop the writers, so no lead is indexed in between, and test the copy:

   ```bash
   cd ~/Lead_Gen
   docker compose -p lead_gen stop worker scheduler
   APP_ENV_FILE=~/env.new docker compose -p lead_gen run --rm --no-deps -T api leadgen preflight
   ```

   The first two lines start with `host`. After them, every check must print `ok`.
   The `embeddings` line shows
   `model=gemini-embedding-2 dimension=1536`; the check also proves that Google
   returns the vectors in the order of the texts. The `qdrant` line says the collection
   is not created yet.

   If the `embeddings` line says `FAIL`, **do not go on to the next step.** Delete the
   copy and start the services again, as described at the end of this section, and tell
   the Architect which word it ends in:

   | Word | Meaning |
   |---|---|
   | `OrderMismatch` | The vectors came back in the wrong order. Leads would be stored under each other's vectors. |
   | `MalformedResponse` | The reply has the wrong number of vectors, or their order is unclear. |
   | `IdenticalVectors` | Two different texts got the same vector. |
   | `DimensionMismatch` | The vectors do not have 1536 numbers. |

4. Fill the new collection. It costs embedding tokens and can be run again if it stops:

   ```bash
   APP_ENV_FILE=~/env.new docker compose -p lead_gen run --rm --no-deps -T api \
     leadgen index reindex --target leads_gemini_embedding_2_1536 --yes
   ```

   It must not print `count mismatch`.

5. Make the copy the live file and start everything:

   ```bash
   install -m 600 ~/env.new ~/Lead_Gen/.env && rm ~/env.new
   docker compose -p lead_gen up -d api worker scheduler
   docker compose -p lead_gen run --rm --no-deps -T api leadgen preflight
   docker compose -p lead_gen run --rm --no-deps -T api leadgen index status
   ```

   The new collection must show `active=yes` and `matches_settings=yes`. Search for a
   company you know in the console.

If anything fails before the last step, delete `~/env.new` and run
`docker compose -p lead_gen up -d worker scheduler`: the live `.env` was never changed.

## 5. Going back

**The chat model** (after step 3, before step 4):

```bash
install -m 600 ~/env.before-gemini ~/Lead_Gen/.env
cd ~/Lead_Gen && docker compose -p lead_gen up -d api worker scheduler
docker compose -p lead_gen run --rm --no-deps -T api leadgen preflight
```

This also undoes any other change made to `.env` since the backup.

**The embeddings:** the same with `~/env.before-gemini-embeddings`. Leads indexed since
the switch are missing from the old collection. Add them with
`leadgen index reindex --target <old collection name> --yes`.

**The chat model but not the embeddings:** change only the `LEADGEN_LLM__` lines back
with `nano`, then `up -d` as above.

**The code.** Older code refuses to start with the Gemini lines. **Before any code
rollback, restore the old LLM lines and run `up -d` first**, as above. Then:

```bash
bash scripts/deploy.sh --rollback
```

`--rollback` also brings back the `.env` that was in the previous folder. So check the
model afterwards with `leadgen preflight`. Deploying an older commit instead copies the
**current** `.env`, which is why the lines must be restored first.

When everything has worked for at least a week, delete the two backups: they hold keys.

```bash
rm ~/env.before-gemini ~/env.before-gemini-embeddings
```
