# Runbook: cut over to the official OpenAI API

Moves chat and embeddings to `https://api.openai.com/v1` and rebuilds the
search index in a new Qdrant collection. Postgres is not modified, and the old
collection stays untouched until step 8, so rollback is a settings change.

Vectors from different embedding models must never share a collection. Every
collection records what produced it: the model, the dimension, the distance and
the embedding **host** (for example `api.openai.com`). The service refuses to
start when the record does not match the settings.

Changing only the embedding host, with the same model and dimension, also fails
closed. Use a new collection plus `reindex`. Use `adopt` for that case only when
you are certain the vectors are identical.

All commands run from the project folder.

| Name | Value in this runbook |
|---|---|
| Old collection | `qualified_leads` (use yours if you changed it) |
| New collection | `qualified_leads_te3s_1536` |
| New embedding model | `text-embedding-3-small`, dimension 1536 |

## 0. Prepare

1. Keep a copy of the working settings: `cp .env .env.pre-cutover`
2. `.env` must hold only `LEADGEN_*` keys. Move `POSTGRES_USER`,
   `POSTGRES_PASSWORD`, `POSTGRES_DB` and `ALEMBIC_DATABASE_URL` into
   `compose.env` (see `compose.env.example`).
3. Build the new image and apply migrations:

   ```bash
   docker compose build
   docker compose run --rm migrate
   ```

## 1. Adopt the old collection

Do this **before changing any model setting**: adopting records that the
collection was built with the settings that are active right now. Without it,
the new release refuses to start against a collection that already has points.

```bash
docker compose run --rm api leadgen index adopt --collection qualified_leads --yes
docker compose run --rm api leadgen index status
```

`adopt` also stamps the embedding host (`host=` in its output). A collection
created before LG-013 has no recorded host, and the service refuses to start
against it (`host_unrecorded`) until this step has run. A recorded host is never
overwritten.

`status` must show `matches_settings=yes` for the old collection, with the
expected `host=`.

If you are upgrading without changing models, stop here and run
`docker compose up -d`.

## 2. Stop the writers

```bash
docker compose stop worker scheduler
```

The API keeps serving from the old collection with the settings it started
with. Do not restart it before step 6.

## 3. Edit `.env`

- Remove `LEADGEN_LLM__BASE_URL` and `LEADGEN_EMBEDDING__BASE_URL`.
- Set `LEADGEN_LLM__API_KEY` and `LEADGEN_EMBEDDING__API_KEY` to OpenAI keys.
- Set `LEADGEN_LLM__MODEL` to the model that passed the evaluation (see
  `eval/README.md`), for example `openai:gpt-5.4-mini`. Use the bare id: a
  `vendor/` prefix is only accepted together with a base URL.
- For a reasoning model (`o*`, `gpt-5` and later) set
  `LEADGEN_LLM__TEMPERATURE=null`, even with effort `none`.
  `LEADGEN_LLM__REASONING_EFFORT` is `none`, `low`, `medium` or `high`.
  `gpt-6-*` models only call tools on Chat Completions with effort `none`.
- Set `LEADGEN_EMBEDDING__MODEL=text-embedding-3-small` and
  `LEADGEN_EMBEDDING__DIMENSION=1536`.
- Leave `LEADGEN_QDRANT__COLLECTION_NAME` unchanged for now.

## 4. Preflight against the new collection name

```bash
docker compose run --rm -e LEADGEN_QDRANT__COLLECTION_NAME=qualified_leads_te3s_1536 \
  api leadgen preflight
```

The first two lines start with `host`. After them, every check must print `ok`.
The `chat` line must end in
`tool_call=ok retry=ok`: the check makes a real tool call with the configured effort
and then makes the model redo one answer, so a model or gateway that cannot do that
fails here (`ToolCallRejected`, `NoToolCall` or `RetryRejected`) and not on the first
lead. The `qdrant` line says the collection is not created yet.
`preflight` writes nothing.

A gateway and the official API are not assumed to behave the same. Before step 6,
replay the chosen model with bare ids against `api.openai.com` on the same
evaluation snapshot (`eval/README.md`, "Record once, replay many"). This costs
LLM tokens only.

## 5. Reindex into the new collection

```bash
docker compose run --rm api leadgen index reindex --target qualified_leads_te3s_1536 --yes
```

It reports how many leads were written. This costs embedding tokens. If it
fails part way, run it again: writes are idempotent.

## 6. Switch

Set in `.env`:

```bash
LEADGEN_QDRANT__COLLECTION_NAME=qualified_leads_te3s_1536
```

Then:

```bash
docker compose up -d
```

## 7. Verify

```bash
docker compose run --rm api leadgen preflight
docker compose run --rm api leadgen index status
```

- The new collection is `active=yes` and `matches_settings=yes`, with
  `host=api.openai.com`. The old one shows `matches_settings=no`, which is
  expected.
- `GET /v1/meta` shows the new models and collection.
- `GET /v1/leads/search?q=...` returns sensible results.
- `docker compose logs worker` shows no repeated upstream errors.

## 8. Roll back, or retire the old collection

**Roll back** (any time before the old collection is dropped):

```bash
docker compose stop worker scheduler
cp .env.pre-cutover .env
docker compose up -d
```

Leads indexed after the switch are missing from the old collection. Rebuild
them with:

```bash
docker compose run --rm api leadgen index reindex --target qualified_leads --yes
```

**Retire**, after at least 7 days without problems:

```bash
docker compose run --rm api leadgen index drop \
  --collection qualified_leads --confirm qualified_leads
rm .env.pre-cutover
```

`drop` refuses the active collection and cannot be undone.
