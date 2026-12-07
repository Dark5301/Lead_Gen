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
- `--category C` and `--limit N` run a subset. A subset is always `INCOMPLETE`.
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
| P6 | At least 90% of the quotes on `QUALIFIED` cases are first-party. Needs `LEADGEN_QUALIFICATION__PROMPT_VERSION=v2`. |
| P7 | No `company_name` keeps a legal suffix. |

An empty group fails its criterion instead of passing silently.

### Cost guard

The run stops with `INCOMPLETE` when Tavily searches exceed 3 per case or LLM
requests exceed (1 + `LEADGEN_LLM__AGENT_RETRIES`) per case. A provider error on
a case is reported as `ERROR` and also makes the verdict `INCOMPLETE`.
