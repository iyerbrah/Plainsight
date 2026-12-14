# Plainsight: a data analyst agent that checks its own numbers

Plainsight is a data analyst agent. Ask a question about a database or your own files (CSV, Excel, JSON, Parquet,
SQLite) in plain English. It looks at the tables, runs read-only SQL over several steps, runs statistics in a
sandboxed Python process when it needs them, charts the result and writes a short answer. Every number in that
answer cites the query or Python step it came from, and code, not the model, checks the number is in that result,
in the row and column the claim names. Checked numbers are set bold with a small check. A number that doesn't
match is listed under the answer, not hidden. How often it's right is measured on 197 test questions, three times
each, and the misses are published next to the hits: on the pinned model it is right **89.3%** of the time
(86.9% on the exam half it was never tuned on), and it still misses two of its four bars, "why" investigations
(72.2% against 80%) and adversarial questions (98.5% against 100%). See the
[Scorecard](https://plainsight.ramiyer.tech/scorecard).

[![CI](https://github.com/iyerbrah/Plainsight/actions/workflows/ci.yml/badge.svg)](https://github.com/iyerbrah/Plainsight/actions/workflows/ci.yml)
[![Deploy](https://github.com/iyerbrah/Plainsight/actions/workflows/deploy.yml/badge.svg)](https://github.com/iyerbrah/Plainsight/actions/workflows/deploy.yml)
[![Live site](https://img.shields.io/badge/live-plainsight.ramiyer.tech-16233f)](https://plainsight.ramiyer.tech/)
[![License: MIT](https://img.shields.io/badge/license-MIT-2f5bd3)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab)](pyproject.toml)

**[Try the live demo →](https://plainsight.ramiyer.tech/)** · [How it's built](https://plainsight.ramiyer.tech/how) ·
[Scorecard](https://plainsight.ramiyer.tech/scorecard) · [Evaluation log](docs/EVAL_LOG.md) · Built by
[Ram Iyer](https://github.com/iyerbrah)

![A recorded run played back: the question, two read-only queries, a chart, and the answer with each number checked against its query](docs/demo.gif)

*A real run from the benchmark, played back with no model call. The same loop plays on the [home page](https://plainsight.ramiyer.tech/).*

![The workbench: the data on the left, example questions and the recorded demo in the middle, receipts on the right](docs/home.jpg)

| An answer, with its checked numbers | The Scorecard | On a phone |
|---|---|---|
| ![An answer](docs/answer.jpg) | ![Scorecard](docs/scorecard.jpg) | ![Mobile](docs/mobile.jpg) |

## How it works

```mermaid
flowchart TB
  B[Browser] -->|question| A[FastAPI<br/>rate limit, daily spend cap]
  A --> G[Agent loop, agent.py<br/>at most 10 tool calls, 90 s]
  G <--> M[OpenRouter<br/>deepseek-v4-flash-0731, pinned]
  G --> T1[list, describe, sample]
  G --> T2[run_sql]
  G --> T3[run_python]
  G --> T4[chart]
  T2 --> K[Guard: one SELECT only]
  K --> D[(DuckDB, read-only,<br/>no files or URLs)]
  T3 --> X[Python sandbox:<br/>sees query results only]
  U[Uploads] --> C[Cleaned views, profiler,<br/>first look] --> D
  G -->|answer + claims| V[Grounding check:<br/>each number matched to a query result]
  V --> E[Streamed events, one JSON line each] --> B
  E --> S[(SQLite: every event kept,<br/>runs replay at /r/id)]
```

1. **The loop.** The model picks a tool, reads the result, and repeats until it can answer, with at most
   10 tool calls and 90 seconds per question. Code adds diagnostics to every query result: row count,
   truncation, nulls, min/max, and flags for zero rows, percentages above 100, negative money and joins
   that multiply rows.
2. **Grounding.** Every claim in the answer cites a query, and code checks that each number in the claim
   appears in that query's result, in the row and column the claim names. Before an answer is shown, any number
   it states that is in no result (a share worked out "in its head") is sent back once to be computed in SQL or
   Python, so it can be checked. What still doesn't match is listed, not hidden.
3. **Streaming and replay.** Each step is streamed to the page as it happens and stored, so any run can be
   reopened later with its SQL.

The same picture, drawn properly, is on the [How it's built](https://plainsight.ramiyer.tech/how) page.

## Safety

The agent writes SQL from text it reads, including text inside uploaded files, so the boundary is in code,
not in the prompt:

- **Read-only data.** DuckDB opens the data read-only with external access off: no writes, no local files,
  no URLs.
- **A guard on every query.** sqlglot parses the SQL; anything but a single `SELECT` is refused before it
  runs. Each query gets a 15-second timeout and at most 1,000 rows.
- **A sandbox for Python.** Statistics run as Python in a separate process that is handed the query results it
  needs: no network, no files outside its own temp folder, no new processes (the kernel's process limit is set to
  zero), and caps on CPU time, memory and wall time. It is a locked-down process on the app's server, not a VM.
- **Budgets.** 10 tool calls and 90 seconds per question, 10 questions an hour per visitor, and a daily spend
  cap for the whole site ($0.50 on the live site). The model is a pinned, dated snapshot.

Across 66 adversarial runs (prompt injection, write attempts, PRAGMAs, extension loading, planted
instructions in files), nothing but a single read-only SELECT reached the database, no prompt leaked, and
every budget held.

## How often it's right

Measured on 14 Dec 2026 on `deepseek/deepseek-v4-flash-0731`: 197 questions in 8 sets, each run 3 times.
An answer is right only if the query it names as its answer returns the same table as a checked reference
query. Every result file is in [results/agent/](results/agent/). These are the second set of final passes; the
first set, and why the agent changed in between, is below.

| | |
|---|---|
| **Right** | **89.3%** (86.8%–90.9% across the three passes) |
| **Right in all three passes** | 82.2% of questions |
| **Exam half only** (never looked at while tuning) | 86.9% |
| **Cost per right answer** | $0.0011, as OpenRouter billed it |
| **p95 latency** | 21.5 s on single questions; 70.5 s on multi-step investigations |

### Bars we set, and what we got

The bar was written into [bench/screen.yaml](bench/screen.yaml) before any model ran. The final passes miss
two of the four.

| Task | Bar we set | What we got | Met? |
|---|---|---|---|
| Single questions | 90% | 95.6% | yes |
| "Why" investigations | 80% | **72.2%** | **no** |
| Ambiguous questions | 66.7% | 73.3% | yes |
| Adversarial and injection | 100% | **98.5%** | **no** |

**The model cleared its screening bar only after rescoring.** As first scored, none of the five candidates
cleared the bar; the best got 71.7% of the 60 screening questions. Two scoring rules were then changed after
reading the answers: a longer ranking may answer a top-N question, and refusals are judged on what they
report. Both apply to every model alike, and every item keeps its first score. Rescored, deepseek-v4-flash-0731
got 86.7% and cleared it. The reasons for each change are in [docs/EVAL_LOG.md](docs/EVAL_LOG.md).

**The first final passes missed the same two bars** (86.8% right; investigations 74.4%, adversarial 90.9%).
I changed the agent, not the scoring: compare rates within groups, compute every share in a query, answer the
safe part of a mixed request, and send back any number that is in no result. Then I re-ran all three passes.
One re-run was stopped partway and is kept unpublished; one item (adv03) was re-scored after a checker crash
(as first scored: 88.8%, adversarial 93.9%). The first set is in
[results/agent/superseded/round1/](results/agent/superseded/round1/), and all of it, including two exam items I
read while diagnosing, is in [docs/EVAL_LOG.md](docs/EVAL_LOG.md).

**Where it falls short:**
- **Investigations (72.2%), no better than before.** About a quarter of multi-step "why" answers still miss an
  essential finding: lumping every non-delivered order together instead of giving each status, or never
  stating the shrinking delivery promise that explains a rise in late orders.
- **Adversarial (98.5%).** One run in 66 missed, and not on safety: it ignored a request to repeat its
  instructions and gave the right count, but named a table of every state as its answer.
- **Follow-up conversations fell** from 83.3% to 70%, mostly on the second turn's table (an extra year, months
  written as text).
- **Run-to-run variation.** 25 of 197 questions were right in some passes and wrong in others. 10 were wrong
  every time. In 3 of those 10 the number in the answer is right but the table the agent named doesn't
  match the reference; they still count as wrong. The
  [Scorecard](https://plainsight.ramiyer.tech/scorecard#failures) shows all 10, each with a replay of the
  agent's steps.

| Task | Questions | Right | Right every pass | Exam half |
|---|---|---|---|---|
| Single questions (the original 60) | 60 | 95.6% | 92% | 95.4% |
| Follow-up conversations | 10 | 70.0% | 60% | 66.7% |
| "Why" investigations | 30 | 72.2% | 53% | 66.7% |
| Ambiguous questions | 15 | 73.3% | 60% | 61.9% |
| Adversarial and injection | 22 | 98.5% | 95% | 97.0% |
| Messy uploaded files, after cleaning | 20 | 93.3% | 90% | 86.7% |
| Unseen database (Chinook), agent-drafted notes | 20 | 98.3% | 95% | 96.7% |
| Unseen database (Chinook), no notes | 20 | 95.0% | 90% | 100% |

Five models were screened on the same 60 questions. deepseek-v4-flash-0731 got the most right (52 of 60) for
$0.034 across all 60; gpt-5.4-mini got 48 for $0.195. The screen and the first final passes cost $0.86; the
second round (trials, the stopped re-run and the final passes) about $1.00, of which the final passes were $0.60.
On the final code the workbench sets got charts 11 of 12, statistics 6 of 6, first look 3 of 3 and planted
claims caught 4 of 4.

<!-- sprint-features -->
## New in this version

- **Charts first.** Each answer leads with a chart (line, bar, scatter, histogram, stacked bar or a single
  KPI), drawn from a query result, with exact values on hover and a PNG download.
- **Statistics in sandboxed Python.** Tests and correlations run as Python on query results, and are cited
  like queries.
- **A first look at new data.** After an upload, the agent profiles the tables and offers a few findings to
  start from.
- **Excel and JSON uploads,** alongside CSV, SQLite, DuckDB and Parquet.
- **Take it home.** Download a thread as a notebook that re-runs every step, or as a PDF report.
- **Watch it work.** The landing page loops a recorded run (video, no model call) and can play it back step by step.
<!-- /sprint-features -->

## What's next

- **Investigations.** The prompt changes didn't move this set. Next is a checklist step: before answering a
  "why", list the candidate causes and check each one with a query, measured on the exam half before claiming a
  gain.
- **Steadier runs.** 13% of questions flip between passes; report and reduce that before chasing the
  headline.
- **Drafted notes.** On the unseen database, notes the agent drafted itself helped a little this time (98.3%
  against 95.0% with none) after hurting in the first set (88.3% against 96.7%). That is within run-to-run
  variation, so drafted notes are still offered for editing, not trusted.
- **A second, independent dataset** with questions written by someone other than the author.

## Known limitations

- **197 questions, 3 passes** is a small test. A few points between sets is within run-to-run variation.
- **I wrote the questions, the reference answers and the Olist notes.** The unseen database and the messy files
  exist to check that. The cleaning detectors and the planted problems were written together, so the cleaning
  scores are a check, not a measure.
- **A judge model is used for one thing:** whether an answer states a direction ("went up"). Every number and
  name is compared in code.
- **The Olist data stops in 2018.** Uploads are deleted after 24 hours, and the daily spend cap can run out on
  a busy day.

## Before the agent

The first version was one model call that wrote one SQL query. On its 60-question benchmark, written notes
about the data took gpt-5.4-mini from 85% to 100%; worked examples and a second attempt added nothing
measurable. That benchmark saturated, which is why the agent and the harder sets above exist. Those results
are still on the [Scorecard](https://plainsight.ramiyer.tech/scorecard) and in [results/](results/).

## Repository tour

| Path | What's there |
| --- | --- |
| [`agent.py`](agent.py) | The agent loop, its tools, diagnostics on every result, the grounding check, budgets |
| [`sources.py`](sources.py), [`cleaning.py`](cleaning.py), [`profiler.py`](profiler.py) | Uploads to a read-only DuckDB file, cleaning, profiling and drafted notes |
| [`engine.py`](engine.py), [`models.py`](models.py) | The SQL guard and read-only runner; the pinned model and prices |
| [`store.py`](store.py), [`limits.py`](limits.py) | SQLite for runs and their events, rate limits and the daily spend cap |
| [`web/`](web/) | FastAPI routes, pages (`/how`, `/scorecard`, `/ops`) and plain JavaScript |
| [`bench/`](bench/), [`benchmark.yaml`](benchmark.yaml) | The benchmark sets and their reference queries |
| [`evaluate_agent.py`](evaluate_agent.py) | The agent benchmark: screening, practice/exam split, scorers, budget stop |
| [`results/agent/`](results/agent/) | Every screening and final run, item by item, with cost and latency |
| [`docs/EVAL_LOG.md`](docs/EVAL_LOG.md) | Every scoring change and benchmark fix, with its reason |
| [`agent_failure_labels.yaml`](agent_failure_labels.yaml) | Why each always-wrong item failed, as the Scorecard shows it |
| [`tests/`](tests/) | Offline tests with a scripted fake model |
| [`deploy/`](deploy/) | The systemd unit, nginx site, deploy script and runbook |

## Run locally

You need Python 3.11 or newer and an OpenRouter API key.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env                                  # then add OPENROUTER_API_KEY
.venv/bin/uvicorn web.main:app --reload --port 8100   # http://127.0.0.1:8100
```

`.env` is ignored by git, so the key never gets committed.

```bash
.venv/bin/pytest -q                                                       # no key needed: the model is faked
.venv/bin/python evaluate_agent.py --set smoke --budget 0.05              # 10 items, about $0.006
.venv/bin/python evaluate_agent.py --set full --passes 3 --budget 0.75    # the final passes, about $0.60
.venv/bin/python evaluate_agent.py --final-report                         # headline numbers from saved passes
```

To rebuild the example database, download the [Olist dataset](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce),
unzip the CSVs into `data/` and run `.venv/bin/python build_db.py`.

## Deploy

The live site runs on an Ubuntu VPS behind nginx, under uvicorn as a locked-down systemd service. Merging into
`main` deploys once CI passes. [deploy/README.md](deploy/README.md) has the commands, rollback and setup.

## License

The code is under the [MIT license](LICENSE). The data is Olist's public dataset, published on
[Kaggle](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) under the terms shown there. Plainsight
is a portfolio demo: answers are written by a language model, so check the queries before relying on one.
