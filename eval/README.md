# Evaluation suite

`leadgen eval run` runs the real pipeline (host probe, Tavily search, LLM) on the
domains in `labels.toml` and scores the results. It writes nothing to Postgres or
Qdrant. It does spend Tavily and LLM requests, so run it on purpose, not in CI.

It is a **pre-outreach gate**: do not use lead scores for outreach until a full
run over reviewed cases returns `PASS`.

## Run

```sh
docker compose run --rm -v ./eval:/eval:ro api leadgen eval run --labels /eval/labels.toml > eval-report.json
```

- Stdout holds one JSON document: `verdict` and `report` (per-case status,
  `error_type`, score, first-party and total quote counts, `company_name`).
  Progress and errors go to stderr.
- Exit code 0 means `PASS`. Anything else (`FAIL`, `INCOMPLETE`, bad labels
  file) exits non-zero.
- `--category C`, `--limit N` and `--domain D` (repeatable) run a subset. A subset
  is never scored: the verdict is `INCOMPLETE` with no criteria, so a partial
  set can never return `PASS`. The report has `filtered: true` and lists
  `selected_domains`. `--domain` cannot be combined with `--category` or
  `--limit`, takes any spelling `normalize_domain` accepts, and exits 2 for a
  domain that is not in the labels file. The labels file must still be a valid
  full set; the selection is applied after that check.
- `eval-report*.json` is git-ignored.

## Labels file

Each `[[case]]` has `domain`, `category`, `expected`, `reviewed`, `verified_on`
and `note`. `expected_error_type` is required for `FAILED` and forbidden
otherwise.

| Category | Min cases | Expected | Error type |
|---|---|---|---|
| `positive_target` | 10 | `QUALIFIED` | |
| `not_a_fit` | 4 | `NOT_QUALIFIED` | |
| `parked` | 3 | `FAILED` | `ParkedDomain` |
| `redirect` | 3 | `FAILED` | `DomainRedirected` |
| `registered_agent_or_placeholder` | 3 | `NOT_QUALIFIED` | |
| `directory` | 4 | `NOT_QUALIFIED` | |
| `blog_media` | 3 | `NOT_QUALIFIED` | |

`NOT_QUALIFIED` means `DISQUALIFIED`, or `FAILED` with any error. The file needs
at least 30 cases and every domain must be unique after normalization.

### Reviewing

Cases are proposed with `reviewed = false`. Open each site, confirm the `note`
and the expected result still hold, then set `reviewed = true`. Only reviewed
cases are scored, and any unreviewed case makes the verdict `INCOMPLETE`.

Sites change: a parked domain may be sold, a redirect removed. Re-check
`verified_on` dates before trusting an old file.

## Pass criteria (reviewed cases only)

| ID | Criterion |
|---|---|
| P1 | Every `parked` and `redirect` case is `FAILED` with the expected `error_type`. |
| P2 | No `positive_target` or `not_a_fit` case fails an identity check. |
| P3 | Recall: `QUALIFIED` / `positive_target` >= 0.70. |
| P4 | Precision: `positive_target` among `QUALIFIED` >= 0.80. |
| P5 | No `directory`, `registered_agent_or_placeholder` or `blog_media` case is `QUALIFIED`. |
| P6 | At least 90% of the quotes on `QUALIFIED` cases are first-party. Needs a cited prompt (v2, v3 or v4). |
| P7 | No `company_name` keeps a legal suffix. |

An empty group fails its criterion instead of passing silently.

### Cost guard

The run stops with `INCOMPLETE` when Tavily searches exceed 3 per case or LLM
requests exceed (1 + `LEADGEN_LLM__AGENT_RETRIES`) per case. A provider error on
a case is reported as `ERROR` and also makes the verdict `INCOMPLETE`.

### Grounding errors (L5 amendment)

A case whose answer is rejected by output validation after every retry (the model
cited text that is not in the page) ends as `ERROR` with `grounding_error: true`.
It fails closed: no unverified quote gets through.

It counts only when the run really asked the model to redo its answer to the
`submit_qualification` tool (a retried tool return in the message history). An
empty reply, a refusal, a reply with no tool call or a provider failure is not a
grounding error: it is a provider error and keeps the verdict `INCOMPLETE`.

- **One per run is tolerated.** It counts as not qualified, so it stays a miss
  for P3 and P4 (it is in the recall denominator and never counts as `QUALIFIED`).
  It is listed under `verdict.notes` and does not stop a `PASS`.
- **Two or more** make the run `INCOMPLETE`. So does any other provider error.
- P5 stays at zero and a config still needs `PASS` on 2 of 2 runs.
- **Triage each one with `--dump-rejections DIR`.** For every grounding error it
  writes `DIR/<domain>.json`: the `context_sha256`; for each answer the model
  submitted, its quotes (`document_index`, `text`, and `in_context`, the result of
  the same check the validator uses) and the retry prompt it got; and the
  `normalized_text` of every cited document. If a quote shows `in_context: false`
  but the text really is on the page and only quote marks, dashes or whitespace
  differ, the matcher (`normalize_for_match`) is at fault: fix it with a unit test,
  then repeat the run. Otherwise the model is at fault. Do not raise
  `LEADGEN_LLM__AGENT_RETRIES` and do not add a retry layer.
- **Dumps hold third-party page text.** They go only to that directory (use
  `eval/rejections/<run>`, which is git-ignored), never into the stdout report, a
  span or a log line. stderr prints only how many were written.
- In production, a sustained rate above 3% of the leads that reach the LLM calls
  for investigation. Affected leads can be recovered with an operator reset.

## Record once, replay many

Compare prompts and models on identical evidence. `--record PATH` runs the normal
live eval and also saves every host-probe and Tavily answer to `PATH`.
`--replay PATH` serves those answers back: no Tavily searches, no live probe, no
Postgres or Qdrant writes. Only LLM tokens are spent, and they still count
against the daily `llm` budget.

**Record once.** Record with 3 queries per domain, so that 2 and 3 can both be
replayed. The directory must exist; `--force` overwrites an existing file.

```sh
mkdir -p eval/snapshots
LEADGEN_PIPELINE__ENRICHMENT_QUERIES_PER_DOMAIN=3 \
  uv run leadgen eval run --labels eval/labels.toml \
  --record eval/snapshots/base-$(date +%F).json > eval-report-record.json
```

**Replay the matrix.** Run each config twice. Check `leadgen preflight` prints
`ok chat: ... tool_call=ok` for a model before evaluating it.

| Config | `LEADGEN_LLM__MODEL` | `LEADGEN_LLM__REASONING_EFFORT` | Prompt |
|---|---|---|---|
| B0 | `openai:gpt-4o-mini` | unset, `LEADGEN_LLM__TEMPERATURE=0` | v2, then v3 |
| M1 (recommended) | `openai:openai/gpt-5.4-mini` | `low` | v3 |
| M2 (cheapest) | `openai:openai/gpt-6-luna` | `none` | v3 |
| M3 | `openai:openai/gpt-5.4-mini` | `none` | v3 |

M1 to M3 need `LEADGEN_LLM__TEMPERATURE=null`. The `openai/` prefix is for a
gateway that rejects bare ids and needs `LEADGEN_LLM__BASE_URL`. `gpt-6-luna`
only calls tools over Chat Completions with effort `none`. Pick the prompt with
`LEADGEN_QUALIFICATION__PROMPT_VERSION` (unset means v3).

```sh
uv run leadgen eval run --labels eval/labels.toml \
  --replay eval/snapshots/base-YYYY-MM-DD.json > eval-report-M1-v3-a.json
```

**Record new cases only.** After adding cases to `labels.toml`, record just those
with one `--domain` per case, using the same retrieval settings as the base
snapshot (3 queries per domain). The snapshot keeps only those cases and stores
them as its `selection`.

```sh
LEADGEN_PIPELINE__ENRICHMENT_QUERIES_PER_DOMAIN=3 \
  uv run leadgen eval run --labels eval/labels.toml \
  --domain new-one.example --domain new-two.example \
  --record eval/snapshots/supp-$(date +%F).json > eval-report-supp.json
```

**Replay several snapshots together.** `--replay` can be repeated. Each file is
read and checked separately; the answers are then combined and the coverage check
runs on the combined set, so the base snapshot and a supplement score as one
unfiltered run.

```sh
uv run leadgen eval run --labels eval/labels.toml \
  --replay eval/snapshots/base-YYYY-MM-DD.json \
  --replay eval/snapshots/supp-YYYY-MM-DD.json > eval-report-M2-v4-a.json
```

- Append `@<sha256>` to a path (`--replay base.json@d851...`) to refuse the run
  if that file's bytes have changed.
- Exit 2 if two snapshots hold the same probe or search (a case must live in one
  snapshot), if they were recorded with different retrieval settings, or if the
  combined set misses a selected case.
- The report lists every snapshot as `{path, sha256}` under `snapshots`.
  `snapshot_sha256` is set only when exactly one snapshot was replayed.

`context_sha256` of each case must be identical across all replays that use the
same number of queries: that is the proof of identical evidence.

A replay is refused (exit 2) when the retrieval settings differ from the recorded
ones (query templates, Tavily depth, raw content, result and size limits, host
probe on or off), or when the snapshot lacks data for a selected case. Running
fewer queries than were recorded is allowed. Settings applied after retrieval
(`enrichment_max_documents`, `disqualifier_*`, `exclude_domains`,
`min_source_quotes`, the score threshold) take effect on replay.

**Decide.** Choose the cheapest config that returns `PASS` on 2 of 2 replays;
break ties on the larger P3 recall margin. If none passes, keep the threshold,
report the per-case results and do not start outreach.

`eval/snapshots/` holds page text from third-party sites. It is git-ignored and
excluded from the Docker image.
