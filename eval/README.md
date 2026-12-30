# Evaluation suite

`leadgen eval run` runs the real pipeline (host probe, Tavily, LLM) on the
domains in `labels.toml` and scores the results. It writes nothing to Postgres or
Qdrant. It does spend Tavily and LLM requests, so run it on purpose, not in CI.

It is a **pre-outreach gate**: do not use lead scores for outreach until a full
run over reviewed cases returns `PASS`.

The target is an independent industrial parts distributor with 20 to 250 employees
and visible manual work.

## Run

```sh
docker compose run --rm -v ./eval:/eval:ro api leadgen eval run --labels /eval/labels.toml > eval-report.json
```

- Stdout holds one JSON document: `verdict` and `report` (per-case status,
  `error_type`, score, first-party and total quote counts, `company_name`,
  `visible_employees`, `visible_locations`; with prompt v5 also `business_type`,
  `stated_employees`, `stated_locations` and `rejection_reasons`).
  Progress, errors and the research coverage table go to stderr.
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
otherwise. Only `closed_to_us` may leave it out.

| Category | Min cases | Expected | Error type | Meaning |
|---|---|---|---|---|
| `positive_target` | 10 | `QUALIFIED` | | independent distributor, 20-250 employees, visible manual work |
| `mid_size` | 2 | `QUALIFIED` | | the same with 251-500 employees |
| `too_big` | 5 | `NOT_QUALIFIED` | | over 500 employees |
| `manufacturer` | 4 | `NOT_QUALIFIED` | | mainly sells what it makes |
| `vendor` | 3 | `NOT_QUALIFIED` | | sells software, AI or automation |
| `already_automated` | 2 | `NOT_QUALIFIED` | | quoting or ordering is already automated |
| `not_a_fit` | 4 | `NOT_QUALIFIED` | | a real company of another kind |
| `parked` | 3 | `FAILED` | `ParkedDomain` | a parked or for-sale page |
| `redirect` | 3 | `FAILED` | `DomainRedirected` | sends visitors to another domain |
| `registered_agent_or_placeholder` | 3 | `NOT_QUALIFIED` | | no real company behind the site |
| `directory` | 4 | `NOT_QUALIFIED` | | lists other companies |
| `blog_media` | 3 | `NOT_QUALIFIED` | | publishes articles |
| `closed_to_us` | 0 | `FAILED` | `SiteRefused` or `SiteUnreachable`, optional | refuses our visitor or its `robots.txt` forbids it, so we do not read it (LG-020) |

`NOT_QUALIFIED` means `DISQUALIFIED`, or `FAILED` with any error. The file needs
at least 30 cases and every domain must be unique after normalization.

### Company size

Three optional fields say how big a company is:

- `employees`: a whole number, at least 1;
- `employees_year`: the year of that number, 2000 to 2100;
- `size_source`: who says so, 5 to 300 characters.

They come together or not at all. `positive_target`, `mid_size` and `too_big` require
them, with `employees` inside the category's range. The limits are in
`src/leadgen/domain/company_size.py`.

### Who may change a label

Labels change only on independent evidence about the company and with the operator's
approval, never because of what the model answered. That includes the size fields.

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
| P2 | No real company fails an identity check: `positive_target`, `mid_size`, `too_big`, `manufacturer`, `vendor`, `already_automated`, `not_a_fit`. |
| P3 | Recall: `QUALIFIED` / `positive_target` >= 0.70 (11 of 15). |
| P4 | Precision: `positive_target` among `QUALIFIED` >= 0.80. `mid_size` cases and excused `too_big` cases are left out. |
| P5 | No `directory`, `registered_agent_or_placeholder` or `blog_media` case is `QUALIFIED`. |
| P6 | At least 90% of the quotes on `QUALIFIED` cases are first-party. Needs a cited prompt (v2 to v5). |
| P7 | No `company_name` keeps a legal suffix. |
| P8 | At most 1 `QUALIFIED` among `manufacturer`, `vendor` and `already_automated` together. |
| P9 | No `too_big` case is `QUALIFIED` when its size was visible. |

`closed_to_us` cases are part of no criterion, whatever their result. `verdict.notes`
lists them.

P1 to P4, P6, P8 and P9 fail when they have no cases to judge, instead of passing
silently. P5 and P7 only look for bad cases, so they pass when there are none.

### Visible size and excused cases

Some large companies never state their size on the pages we read. The scoring cannot
know it then, so the evaluation does not blame the scoring.

For each case, a text check that does not use the model
(`src/leadgen/utils/stated_size.py`) looks for the largest number next to an employee
word or a location word on the company's own pages. The report keeps the two numbers
as `visible_employees` and `visible_locations`, never the text.

- A size is **visible** when `visible_employees` is over 500 or `visible_locations`
  is 50 or more. A `QUALIFIED` `too_big` case then fails P9 and counts against P4.
- Otherwise a `QUALIFIED` `too_big` case is **excused**: P4 and P9 ignore it and
  `verdict.notes` lists it.

The check reads digits only ("six locations" is not seen). It skips bare numbers that
look like a year (1900 to 2099) or have five digits (a postcode), so "10000 employees"
without a comma is not seen either.

`verdict.notes` also lists each `mid_size` case that was not `QUALIFIED`. Notes never stop
a `PASS`.

### What prompt v5 adds

v5 also asks what kind of company it is (`business_type`) and which size its own pages
state. Python then decides, and gives every reason against a company:

| `rejection_reasons` | When |
|---|---|
| `manufacturer` | it mainly sells what it makes |
| `automation_vendor` | it sells automation |
| `too_big` | over 500 stated employees; or no stated headcount and at least 50 stated locations |
| `no_manual_work` | automation is required and none is needed |
| `low_score` | the score is under the minimum |
| `few_own_quotes` | too few quotes from its own pages |

A lead is `QUALIFIED` exactly when there is no reason. The first three exist for v5 only.

`stated_employees` and `stated_locations` count only when a quote with that number is
verbatim on one of the company's own pages. "200 employees" does not count when the page
only says "1,200 employees". A size that fails the check is "not stated"; it never costs
another request and never fails the case.

`visible_*` and `stated_*` are different on purpose. `visible_*` is the text check behind
P4 and P9, which never rejects a company. `stated_*` is what the model reported and Python
confirmed. P9 also counts a company as visibly too big when it states 300 employees **and**
60 locations, which v5 keeps; no current case is like that.

The evaluation does not use the block list (`src/leadgen/utils/blocked_domains.py`): it
judges those companies itself.

### Cost guard

The run stops with `INCOMPLETE` when the estimated Tavily credits exceed what
research can cost per case (5 with the default settings: Map 3, Extract 1,
fallback search 1) or LLM requests exceed (1 + `LEADGEN_LLM__AGENT_RETRIES`) per case.
In agent mode the limits are `LEADGEN_RESEARCH__MAX_CREDITS` credits and 40 more requests. A provider error on
a case is reported as `ERROR` and also makes the verdict `INCOMPLETE`.

### Research coverage

Each case in the report has a `coverage` object, and `report.coverage` holds the
totals. stderr prints the same as a table. It says which evidence the model got:

- `homepage_used`, and `page_types`: the picked pages it received (`quote`,
  `ordering`, `credit`, `careers`, `contact`, `about`, `integration`);
- `map_ran` and `fallback_ran`, with the error type if that call failed;
- `extract_failed`: picked pages Tavily could not fetch;
- totals: `friction_pages` (cases with a quote, ordering, credit or careers page),
  `no_evidence`, `site_unreachable` and the estimated `tavily_credits`. In a replay
  the credits are what the recording cost; nothing is spent.

It is informational: no criterion reads it. The table's `size` column shows the visible
size, which P4 and P9 do read: `emp 9000`, `loc 200`, both, or `-`. The `reasons` column
shows the rejection reasons of a v5 case.

### Tokens and time

Since LG-018 each case, and the report as totals, has an `llm` object: `requests`,
`input_tokens`, `output_tokens` (thinking included, as it is billed), `thinking_tokens`,
`cut_off` and `seconds`. stderr prints the totals in one line. It comes from the model's
messages, so failed cases count too. No criterion reads it, and older reports without it
still load.

- `cut_off` counts answers that hit the output limit. A cut-off answer is asked for again
  like a rejected one, so a case that fails this way can show `grounding_error: true`.
- A request that failed or timed out reports no tokens, although it may be billed.
- `report.llm_requests` is older and counts only the cases that got a verdict.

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
`--replay PATH` serves those answers back: no Tavily calls, no live probe, no
Postgres or Qdrant writes. Only LLM tokens are spent, and they still count
against the daily `llm` budget.

**Record once.** A full recording costs at most 5 Tavily credits per case that
passes the identity checks: 295 for the 65 cases before LG-020, of which 59 pass. It is
usually much less: the 41 cases of LG-016 cost 57. The directory must exist;
`--force` overwrites an existing file.

`LEADGEN_BUDGET__TAVILY_DAILY` does not stop an evaluation. It only affects a running
service when the evaluation shares its Redis: the credits then count against that
service's daily cap. The procedure below uses a throwaway Redis, so nothing pauses and
no cap needs raising.

Snapshots recorded before LG-016 (schema 1) are refused: they hold two fixed
searches per company, not the pages research reads now. Record them again.

```sh
mkdir -p eval/snapshots
uv run leadgen eval run --labels eval/labels.toml \
  --record eval/snapshots/base-$(date +%F).json > eval-report-record.json
```

**Replay the matrix.** Run each config twice. Check `leadgen preflight` prints
`ok chat: ... tool_call=ok retry=ok` for a model before evaluating it.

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
with one `--domain` per case, using the same research settings as the base
snapshot. The snapshot keeps only those cases and stores
them as its `selection`.

```sh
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
- Exit 2 if two snapshots hold the same probe or Tavily call (a case must live in one
  snapshot), if they were recorded with different retrieval settings, or if the
  combined set misses a selected case.
- The report lists every snapshot as `{path, sha256}` under `snapshots`.
  `snapshot_sha256` is set only when exactly one snapshot was replayed.

`context_sha256` of each case must be identical across all replays: that is the
proof of identical evidence.

A replay is refused (exit 2) when the settings that decide the evidence differ from
the recorded ones (`LEADGEN_RESEARCH__*` except the timeouts, Tavily result count
and raw format, host probe on or off), or when the snapshot lacks data for a
selected case. A change to the page picker's keywords can ask for pages that were
not recorded; that shows up as missing data too. Settings applied after retrieval
(`enrichment_max_documents`, `disqualifier_*`, `min_source_quotes`, the score
threshold) take effect on replay. `exclude_domains` never does: an evaluation, live or
replayed, judges every case in the labels file.

**Decide.** Choose the cheapest config that returns `PASS` on 2 of 2 replays;
break ties on the larger P3 recall margin. If none passes, keep the threshold,
report the per-case results and do not start outreach.

`eval/snapshots/` holds page text from third-party sites. It is git-ignored and
excluded from the Docker image.

## Compare reports: how steady are the verdicts?

The same model can answer differently on the same pages. `leadgen eval compare` reads
two or more reports that `leadgen eval run` printed and counts how often that happened.
It is free: no provider call, no database, no Redis. Like every `leadgen` command it
does need valid settings (`.env`).

```sh
uv run leadgen eval compare eval-report-a.json eval-report-b.json > eval-report-compare.json
```

Stdout holds one JSON document, stderr a short table. Cases are matched by domain:

- **Comparable**: in every report with the same `context_sha256`. The flip count and
  rate, overall and per category, are over these cases only.
- **Flip**: comparable, and the status is not the same in every report. The table shows
  each report's rejection reasons next to the status, when it has any.
- **ERROR in at least one report**: listed on its own, never a flip. An `ERROR` has no
  `context_sha256`.
- **Changed evidence**: the hashes differ or one is missing. Listed, never a flip.
- **Decided without the model**: every run failed the case the same way before the
  model was asked, for example a parked domain. Only counted.
- **Only in some reports**: missing from at least one report.

The category comes from the last report, and cases whose category differs between the
reports are listed. Models and prompts may differ. Reports written before LG-016 are
refused.

Exit 0 means the comparison was made, even with flips. Exit 2 means fewer than two
files, an unreadable file, or a file that is not an eval report.

## LG-017 baseline

Measures today's scoring (prompt `v4`) on the new labels. It is expected to `FAIL`.

**1. Start a throwaway Redis**, so the credits are not counted by a running service.
Every command below uses it.

```sh
docker run -d --rm --name leadgen-eval-redis -p 127.0.0.1:6390:6379 redis:7.4.2-alpine
export LEADGEN_REDIS__URL=redis://127.0.0.1:6390/0
export LEADGEN_QUALIFICATION__PROMPT_VERSION=v4
```

**2. Record only the 24 new cases**, with the same research settings as
`lg016-2026-12-20.json` (the defaults: set no `LEADGEN_RESEARCH__*`). This costs at most
120 Tavily credits. The exit code is 1, because a selection is never scored.

```sh
uv run leadgen eval run --labels eval/labels.toml \
  --domain denali-industrial.com \
  --domain dunlapindustrial.com \
  --domain midlandtool.com \
  --domain blackandco.com \
  --domain inlandindustrial.ca \
  --domain webersupply.com \
  --domain gomahar.com \
  --domain fd-supply.com \
  --domain teamarg.com \
  --domain bolt.com.au \
  --domain unitedfasteners.com.au \
  --domain divalsafety.com \
  --domain mscdirect.com \
  --domain mwcomponents.com \
  --domain chicagorivet.com \
  --domain southerngear.com \
  --domain paxmachine.com \
  --domain taylordevices.com \
  --domain proton.ai \
  --domain conexiom.com \
  --domain prokeep.com \
  --domain anglera.com \
  --domain cintrasupply.com \
  --domain boltdepot.com \
  --record eval/snapshots/lg017-new.json > eval-report-lg017-record.json
```

**3. Replay both snapshots together, twice,** then compare the two reports. Only LLM
requests are spent.

```sh
for run in a b; do
  uv run leadgen eval run --labels eval/labels.toml \
    --replay eval/snapshots/lg016-2026-12-20.json \
    --replay eval/snapshots/lg017-new.json > eval-report-lg017-baseline-$run.json
done
uv run leadgen eval compare \
  eval-report-lg017-baseline-a.json eval-report-lg017-baseline-b.json
```

**4. Clean up.**

```sh
docker stop leadgen-eval-redis
unset LEADGEN_REDIS__URL LEADGEN_QUALIFICATION__PROMPT_VERSION
```

## LG-017 v5

Decides whether prompt `v5` may go live. The evidence is already recorded, so no Tavily
credit is spent. Three small distributors scored only 6 to 7 in the baseline
(`blackandco.com`, `bolt.com.au`, `gomahar.com`): look at them first when P3 drops.

**1. Use the same kind of throwaway Redis and the same model settings as the baseline.**

```sh
docker run -d --rm --name leadgen-eval-redis -p 127.0.0.1:6390:6379 redis:7.4.2-alpine
export LEADGEN_REDIS__URL=redis://127.0.0.1:6390/0
export LEADGEN_QUALIFICATION__PROMPT_VERSION=v5
```

**2. Replay both snapshots together three times,** then compare the three reports. The
third replay stands in for the record run.

```sh
for run in a b c; do
  uv run leadgen eval run --labels eval/labels.toml \
    --replay eval/snapshots/lg016-2026-12-20.json \
    --replay eval/snapshots/lg017-new.json > eval-report-v5-$run.json
done
uv run leadgen eval compare \
  eval-report-v5-a.json eval-report-v5-b.json eval-report-v5-c.json
```

**3. Decide.**

- Go live only when all three are `PASS` with the same `context_sha256` per case. `eval
  compare` must list no changed evidence. The hashes are also those of the baseline
  reports, so v4 and v5 can be compared directly.
- A `FAIL` ends the attempt.
- A run that is `INCOMPLETE` only because of grounding or provider errors may be
  repeated, once in total.

**4. Clean up** as in step 4 of the baseline. Going live is described in
`docs/runbooks/gcp_vm.md`, "LG-017: switching to prompt v5".

## LG-018 Gemini

Decides whether `openai:gemini-helium` may replace `openai:gpt-6-luna`. Prompt, labels
and evidence stay as they are, so only the model differs. The evidence is recorded: no
Tavily credit is spent, only Gemini tokens ($1.50 per million input, $7.50 per million
output, thinking included).

**1. Settings.** Use the throwaway Redis of the LG-017 baseline, and set the Google key as
`LEADGEN_LLM__API_KEY` without printing it.

```sh
export LEADGEN_REDIS__URL=redis://127.0.0.1:6390/0
export LEADGEN_QUALIFICATION__PROMPT_VERSION=v5
export LEADGEN_LLM__MODEL=openai:gemini-helium
export LEADGEN_LLM__BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
export LEADGEN_LLM__TEMPERATURE=null
export LEADGEN_LLM__REASONING_EFFORT=high
export LEADGEN_LLM__REQUEST_TIMEOUT_S=300
```

**2. Check and smoke test.** `uv run leadgen preflight --only chat` must end in
`tool_call=ok retry=ok`. Then replay `blackandco.com`, `gomahar.com`, `bolt.com.au`,
`chicagorivet.com` and `boltdepot.com` with `--domain`: no provider error, `cut_off` 0 and
`thinking_tokens` above 0. Its `llm` totals give the price of a full replay.

**3. Replay** both snapshots three times per level (`a`, `b`, `c`), one at a time, as in
"LG-017 v5". Start with effort `high`. Use `xhigh` only if `high` does not win, and never
go below `high`.

- A `FAIL` ends the level.
- A run that is `INCOMPLETE` only because of grounding or provider errors may be repeated,
  once per level.

**4. Decide.** Compare the three reports of the level with each other, and together with
`eval-report-v5-a.json`, `-b` and `-c`. Neither may list changed evidence. A level wins
with three `PASS` results, no cut-off answer in any full replay, and no line of this table
true:

| Over the three runs of a level | gpt-6-luna | Clearly worse if |
|---|---|---|
| Small distributors found (of 15) | 12, 12, 13 | below 12 in two or more runs |
| Wrong kinds passed, all runs together | 2 | more than 3 |
| Verdicts that changed between the runs | 4 of 58 | more than 8 |
| Grounding errors, all runs together | 2 of 177 checks | more than 5 |

After a cut-off answer, finish the level, then decide together before trying `xhigh`,
which thinks even longer. If no level wins, change nothing to make it pass.

**5. Clean up** as in step 4 of the baseline, and unset the variables above. Going live is
described in `docs/runbooks/gemini_cutover.md`.

## LG-020 the research agent

Decides whether `LEADGEN_RESEARCH__MODE=agent` may go live. Prompt `v5` and the pass
criteria stay as they are. Before anything is recorded, the architect moves the companies
that refuse us to `closed_to_us` and adds as many new `positive_target` companies.

What is different from the evaluations above:

- **The evidence is not a list of fixed calls any more.** The agent decides what to open and
  search, so a snapshot holds the finished evidence of each company instead: schema 3, with
  the documents, what `robots.txt` and the probe said, and the research record. A replay
  runs only the scoring, needs no network, and gives the same `context_sha256`.
- **Schema 2 snapshots still work** with `LEADGEN_RESEARCH__MODE=pages`. The two kinds cannot
  be combined, and neither replays in the other mode (exit 2).
- **Recording costs more:** at most 12 credits and 46 model requests for each case that is
  researched. Expect up to about $1 per company with `gemini-4-neon`, and about half of that
  with `gemini-helium`. Both are estimates; the report has the real figures. Record a few
  companies with `--domain` first.

**1. Settings.** As in "LG-018 Gemini", with its throwaway Redis, and:

```sh
export LEADGEN_RESEARCH__MODE=agent
unset LEADGEN_RESEARCH__MODEL
```

**The first evaluation is recorded with `research.model` unset, so it runs on Gemini 4
Helium** (`LEADGEN_LLM__MODEL=openai:gemini-helium`), like the scoring. `gemini-4-neon` needs
a recording of its own, because another model finds other evidence.

**2. Record.** stderr shows, per company and in total, the credits, the tokens and dollars of
research, fact checks and scoring, and the cases whose research was cut short.

```sh
uv run leadgen eval run --labels eval/labels.toml \
  --record eval/snapshots/lg020-base.json > eval-report-lg020-record.json
```

**3. Record the cut-short cases again.** Time, a failing model or a failing Tavily can end a
research early. That says nothing about the agent, so record those cases, and those that
ended with a provider error, once more:

```sh
uv run leadgen eval run --labels eval/labels.toml --domain cut-one.example \
  --record eval/snapshots/lg020-again.json > eval-report-lg020-again.json
```

Give both files to every replay, the older one first. A company that is in both is taken
from the later file **only** if the earlier research was cut short or ended with a provider
error; stderr names it. Any other company in two files is refused (exit 2), so a finished
research cannot be recorded until it looks better.

**4. Replay** three times, as in "LG-017 v5", with both files:

```sh
for run in a b c; do
  uv run leadgen eval run --labels eval/labels.toml \
    --replay eval/snapshots/lg020-base.json \
    --replay eval/snapshots/lg020-again.json > eval-report-lg020-$run.json
done
uv run leadgen eval compare eval-report-lg020-a.json eval-report-lg020-b.json \
  eval-report-lg020-c.json > eval-report-compare-lg020.json
```

Go live only when all three are `PASS` and `eval compare` lists no changed evidence. On a
replay the report shows the research cost of the recording; only the scoring is paid again.

**5. Check the research itself.** `eval/research_answers.toml` holds what a person found out
about companies, piece by piece; the comments in the file explain the format. The architect
fills it in from independent evidence, never from what the agent found. The comparison is
free: no model, no network.

```sh
uv run leadgen eval research \
  --replay eval/snapshots/lg020-base.json --replay eval/snapshots/lg020-again.json \
  > eval-report-lg020-research.json
```

| Result | Meaning |
|---|---|
| matching | found, and a fact holds an accepted phrase |
| not matching | found, but no fact holds one: read it, it may be wrong |
| missed | a reader can find it, the agent did not. This is acceptable |
| wrongly claimed | found, although the sheet says there is nothing. **This is the one to look at** |
| rightly not found | nothing there, nothing claimed |

A piece that is missing from the sheet is not compared.

**6. Clean up** as in step 4 of the baseline, and unset the variables. Going live is described
in `docs/runbooks/gcp_vm.md`, "LG-020: the research agent and "Research again"".
