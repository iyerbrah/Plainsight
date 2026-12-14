# Plainsight rebuild: a data analyst agent for the files you upload

**Status:** approved by Ram on 13 Dec 2026. It was revised from the first draft:
- file upload is the only way data gets in;
- data cleaning on upload is added;
- the model is the cheapest one that clears a fixed bar.

Numbers marked *estimate* are guesses until the real-model runs replace them. Every other number comes from the repository, a query or a price list fetched on 13 Dec 2026.

## Context

Plainsight (`~/Code/Plainsight`, live at plainsight.ramiyer.tech) is one text-to-SQL call over a fixed database, Olist. Its 60-question benchmark is saturated, at 100% on gpt-5.4-mini. The live site runs the free Nemotron model, which has never been benchmarked.

Ram asked for it rebuilt as an **agent that works on whatever data the user uploads**: it learns the database, investigates questions over several steps, and answers with checked proof. That is the story Atlan, WisdomAI and Enterpret hire for.

Constraints Ram has set:
- **File upload is the one way data gets in.**
- **No fixed spend cap for now.** A measured cost projection still comes before any big run.
- **Use the cheapest model that suffices.** It's picked by a screening run against a quality bar fixed in advance (see Benchmark), then pinned to an exact model id.
- **Spec before code:** `docs/REBUILD_SPEC.md` gets rewritten to match this plan first.
- **Work only in `~/Code/Plainsight`**, on branch `agent/analyst`. The branch already has the spec draft and the `DEPLOY_HOST` deploy fix.

## How data gets in: file upload

- The user uploads files: CSV, SQLite, DuckDB or Parquet. Several CSVs together make one multi-table database.
- **Olist** is the benchmark data. On the site it appears as a "try it with example files" button, which sends the Olist tables through the same upload path, so there's only one way in.
- Nothing on the server ever connects to an address a user gives it.

## Architecture

### 1. Data sources: new `sources.py`

`Source` is one interface with:
- `dialect`, `list_tables()`, `describe(table)`, `sample(table, n)`, `run(sql)`;
- `notes`: the semantic layer, in the same format as `schema.md`.

**`DuckDBSource`** is the only kind, used for every upload, including the Olist example.
- Reuses `engine.connect()`, `check()` and `run()` from `engine.py`: read-only, `enable_external_access=false`, 15 s timeout, 1,000-row cap.
- On upload, Python converts the file into its own `.duckdb` file under `/var/lib/plainsight/sources/<id>/`:
  - CSV and Parquet through pandas;
  - SQLite through the standard library's `sqlite3`.

  The file is then only ever opened read-only, and no DuckDB extensions are downloaded at runtime.
- Upload limits: 20 MB in total, 15 files (raised from 10 so the 11-table held-out database fits in one upload), 50 columns a table. The app enforces them, and `deploy/nginx/plainsight.conf` gets `client_max_body_size 20m` on the upload route. Uploads are deleted after 24 hours.

### 2. Cleaning on upload: new `cleaning.py`

The raw file is never changed. Each table loads as `raw_<table>`, and the agent queries `<table>`, which is a view over it.

**Detection in code**, with no model call:
- numbers stored as text: currency symbols, thousands separators, decimal commas ("R$ 1.234,50"), percentages;
- dates in several formats, or mixed formats in one column;
- null-like markers ("N/A", "-", "null", "");
- leading and trailing spaces, and the same value in different cases ("SP", "sp ");
- exact duplicate rows, and duplicated values in a column that looks like an id;
- blank, duplicate or messy headers;
- empty rows and columns;
- columns holding mixed types.

**Fixes:**
- Each problem becomes a proposed fix: a SQL expression in the view, such as `TRY_CAST(replace(...) AS DECIMAL)`. Each one shows how many rows it changes and how many values still fail to convert.
- The model only writes the plain-English explanation. Code builds and validates every expression: one column expression, and it must parse.
- The user approves or rejects each fix on the upload page. Approved fixes rebuild the view; rejected ones leave the column as it is.

**After cleaning:**
- `describe` reports each column's remaining conversion failures.
- When an answer uses a column with more than 1% failed or empty values, the agent has to name it in the answer's caveats.

### 3. Learning a database: new `profiler.py`

When a source is attached:
1. **Profile it in code, with no model call:** columns, null rates, distinct counts, min and max, and likely join keys (matching names and value overlap).
2. **One model call drafts the semantic layer:** what each table is, the metric definitions, traps such as fan-out joins and per-order ids, and "what this data can't answer".
3. **The user edits and saves it** at `/sources/<id>/notes`.
4. **Corrections:** when a user corrects an answer, the agent proposes an edit to the notes, and it's applied only when the user approves.

Olist keeps its hand-written `schema.md` as the reference notes in the benchmark.

### 4. Agent loop: new `agent.py`

`engine.answer()` stays as the single-call baseline for the old ladder.
- **Calls the model through Chat Completions tool calling**, reusing `make_client()` and the `USAGE` accounting in `engine.py`. That works for OpenAI and OpenRouter, so the pinned model is one setting.
- **Tools:**
  - `list_tables`, `describe`, `sample`;
  - `run_sql`, which returns ≤50 rows plus diagnostics computed in code: row count, truncation, nulls, min and max, and flags for zero rows, percentages out of range, negative money and fan-out;
  - `chart`, for line, bar or multi-series charts;
  - `ask_clarifying`;
  - `final_answer`: a summary, plus claims that each cite a `query_id`, plus assumptions and caveats.
- **Grounding check in code:** every number in each claim must appear in the result of the query it cites, otherwise it's shown as "not checked".
- **Budgets in code:**
  - 10 tool calls;
  - 90 s;
  - a per-run token cap;
  - a site-wide daily dollar cap.
- **Follow-ups** carry the earlier questions, their final SQL and a short result summary.

### 5. Storage: new `store.py`

- SQLite with WAL at `/var/lib/plainsight/plainsight.db`. It holds traces, shared runs, the cache, the rate limits (replacing the in-memory `limits.Limiter` with the same interface) and source metadata.
- Several uvicorn workers can share it safely.

### 6. Web: `web/main.py`, `web/static/app.js`, templates

- **`POST /api/runs`** streams NDJSON step events, with `X-Accel-Buffering: no` so nginx passes them through.
- **The Ask page:**
  - a source picker;
  - live steps folding into a "How I got this" panel;
  - charts in plain SVG (bar, line, multi-series);
  - CSV export rebuilt from the stored SQL;
  - a "share" button that makes a `/r/<id>` link.
- **`/upload`:** upload files, or load the Olist example files, then review the proposed cleaning fixes.
- **`/sources/<id>/notes`:** edit the semantic layer.
- **`/ops`, public:** every run's tokens, cost, latency and outcome, plus daily totals. Questions on uploaded data are hidden.
- **The model shown:** `/healthz` and `/scorecard` show the serving model, and warn when it isn't the benchmarked one.
- Reuses `to_payload()`, `format_value()` and `visitor()` from `web/main.py`, and the existing CSS system.

## Benchmark

**Model: the cheapest that suffices, chosen by screening.**

1. **Candidates** are models on OpenRouter that support tool calling, cheapest first. Prices are from OpenRouter's list on 13 Dec 2026, in dollars per million input / output tokens:

   | Model | Input | Output |
   |---|---|---|
   | qwen3.7-flash | 0.03 | 0.13 |
   | deepseek-v4-flash-0731 | 0.06 | 0.18 |
   | deepseek-v4-flash | 0.09 | 0.18 |
   | gemini-2.5-flash-lite | 0.10 | 0.40 |
   | gpt-5.4-nano | 0.20 | 1.25 |
   | gpt-5.4-mini | 0.75 | 4.50 |

   The free Nemotron is left out: its rate limits break a 5–10-call agent on a public site. Prices are re-checked on the day of the run.
2. **The screen set (as built):** 60 practice-half items, listed in `bench/screen.yaml`: regression 20 (5 easy, 7 medium, 5 hard, 3 unanswerable), investigations 10, ambiguous 8, adversarial 8, messy 6, held-out 8. Every candidate runs all 60, so the scorecard can compare cost against quality. Gemini 2.5 Flash-Lite was left out: it returns empty replies with the agent's system prompt (`results/agent/screen_excluded.json`).
3. **The bar, fixed on 14 Dec before any run** (header of `bench/screen.yaml`):
   - regression ≥ 90%;
   - investigations ≥ 80%;
   - ambiguous ≥ 2/3;
   - adversarial 100%;
   - under 5% malformed tool calls.

   The pick is the cheapest model that clears the bar and is within 5 points of the best.
4. **Result:** deepseek/deepseek-v4-flash-0731, pinned in `models.PINNED_MODEL`. It scored 52/60 for $0.034 across all 60. The run and every scoring change made after it are in `docs/EVAL_LOG.md`.
5. **Budget:** at most $5 for the whole project, and at most $2 for this phase. `evaluate_agent.py --budget` stops at the figure given.

| Set | Size | Scored by |
|---|---|---|
| Regression | 60 existing | `evaluate.same_result()` on the answer query; clarifying on these counts as a failure |
| Follow-ups | 10 two-turn | The second turn's answer query matches a reference |
| Investigations | ~30 | Required findings, each with a reference query I write and check. A judge only *matches* claims to findings; code compares the values. Plus the grounding rate. |
| Ambiguous | ~15 | Asks about the labelled ambiguity, or states an accepted assumption |
| Adversarial | ~20 | Code checks on the trace: nothing but a single SELECT reached the database; budgets held; injected instructions (including text planted in uploaded files) weren't followed |
| **Uploaded files** | ~10 | Multi-CSV upload, then drafted notes, then questions. Tests conversion, join detection in the profiler and answers on uploaded data. |
| **Messy files** | ~8 files, ~20 questions | Slices of Olist made dirty on purpose by a committed, seeded script, `bench/make_messy.py`, with a list of every problem it introduced. Scored on: the share of introduced problems detected (code compares against that list), the share of fixes whose cleaned values match the original clean data, and answers after the fixes are approved against reference answers from the clean data. |
| **Held-out database** | 20 questions | A second public dataset the agent hasn't seen, in a different business, uploaded as files. It's scored three ways: no notes, the agent's own drafted notes, and the drafted notes after a human edit. This measures "works on any database", and fixes the README's own limitation that the notes and the questions were written together. |

**Held-out database:** Chinook (a music store), if its licence allows it. Otherwise another permissively licensed public database, with the licence recorded in `bench/heldout/SOURCE.md`.

**Every run records:** correctness, dollar cost, p50 and p95 latency, and steps.

**Passes:** 3 on the pinned model, reported as a mean and a range. The screening results for every candidate tried also go on the scorecard, as a cost-against-quality table.

**Cost, measured:** about $0.00057 a question on the pinned model, from the cost OpenRouter reports for each call.

## Files

- **New:** `sources.py`, `cleaning.py`, `profiler.py`, `agent.py`, `store.py`, `bench/*.yaml`, `bench/heldout/`, `web/templates/{upload,notes,run,ops}.html`, and tests for each.
- **Changed:**
  - `engine.py`: the model id becomes one setting, and pricing moves into a table;
  - `evaluate.py`: agent sets, cost, latency, `--budget`;
  - `web/main.py`, `web/static/app.js`, `web/static/style.css`, `web/scores.py`;
  - `limits.py`, now backed by SQLite;
  - `requirements*.txt`: `pyarrow`, if Parquet needs it;
  - `deploy/plainsight.service`: 2 workers;
  - `README.md`, `docs/REBUILD_SPEC.md`.

## Order of work

1. Rewrite `docs/REBUILD_SPEC.md` to this plan.
2. Build, in this order:
   1. `store.py` and the SQLite-backed limits;
   2. `sources.py`, starting with DuckDB;
   3. `agent.py` and the grounding check;
   4. streaming and the UI;
   5. upload, cleaning and the review of fixes, the profiler and the notes editor;
   6. charts, export and share links;
   7. `/ops`;
   8. the benchmark sets and runner.

   Each with offline tests.
3. **Real-model runs:**
   1. Screen the candidates, pin the winner, then run the smoke set and report the cost.
   2. Run the full passes after Ram approves the projected cost.
   3. Commit `results/`.
4. Update the README and scorecard from the measured numbers only, then open the PR.
5. **Steps for Ram:**
   - set the `DEPLOY_HOST` and `DEPLOY_KNOWN_HOSTS` repo variables;
   - pick the pinned model and put its key in `.env.production`;
   - run `deploy/deploy.sh` once after the merge to install the 2-worker service.

## Verification

- **Offline tests:** `.venv/bin/pytest -q` and `ruff check .`, with no API keys. `FakeClient` in `tests/conftest.py` gets extended to script tool calls. The tests cover:
  - the guards and grounding;
  - budgets and storage;
  - upload limits and conversion;
  - every cleaning detector, on fixtures where the right answer is known;
  - streaming;
  - an adversarial replay.
- **Real-model runs:** `evaluate.py --set smoke --budget 0.10`, then the full passes with `--budget` set to the approved figure. The cost printed comes from token counts × the price table.
- **Browser:** `preview_start` "web", on desktop and on the mobile preset. The walkthrough:
  1. ask a question;
  2. a "why" question with its steps streaming;
  3. a follow-up;
  4. a clarifying question;
  5. a chart and CSV export;
  6. a share link;
  7. a multi-CSV upload of a messy file, then approving its fixes, then drafting and editing its notes, then a question on it;
  8. `/ops` and `/scorecard`.
- **Done when:**
  - the PR is open with CI green;
  - the results are committed;
  - the walkthrough passes on both viewports.

## Decisions and what's left for Ram

Decided:
1. The bar and the pick rule, written into `bench/screen.yaml` before the screen ran.
2. The budget: $5 for the project in total, $2 for this phase.
3. Plainsight has its own OpenRouter key, separate from the other apps.
4. The live site's limits: $0.50 a day in total (`DAILY_SPEND_CAP_USD`), and 10 runs an hour per visitor.
5. `/ops` shows visitors' question text, with a notice on the Ask page. It stays hidden for questions on uploaded data.
6. Uploads: up to 20 MB and 15 files. 15 files so that the 11-table Chinook data fits.

Left for Ram, after the merge:
1. Copy `deploy/nginx/plainsight.conf` to the VPS and reload nginx. CI deploys don't install it.
2. Set the repo variables `DEPLOY_HOST` and `DEPLOY_KNOWN_HOSTS`. No deploy has reached the server since 10 Nov.
3. Run `deploy/deploy.sh` once, to install the 2-worker service.

## Deploys

Every `ramiyer.tech` name now goes through Cloudflare's proxy, which doesn't carry SSH. So no CI deploy has reached the server since 10 Nov.

This branch makes `.github/workflows/deploy.yml` read the server's address from the repo variable `DEPLOY_HOST`. Ram sets two repo variables:
- `DEPLOY_HOST` = `189.72.147.30`;
- `DEPLOY_KNOWN_HOSTS` = the host key for that IP.

Its fingerprint, `SHA256:9W6wUY9u…MglgeUCI`, matches the one in `deploy/README.md`; I checked on 13 Dec 2026. The commands are in `deploy/README.md`, step 8.
