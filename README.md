# Plainsight: a data analyst agent that shows its work

Upload your data (CSV, SQLite, DuckDB or Parquet), or use the built-in example of 100,000 real orders from a Brazilian marketplace. Then ask in plain English: *"Which 5 categories have the highest revenue?"*, *"Why did orders jump in November 2017?"*. Plainsight looks at the tables, runs read-only SQL over several steps, checks its own results, and answers with every number tied to the query that produced it.

The goal is an agent that works reliably, at the lowest cost that does the job. Both are measured, not claimed: [evaluate_agent.py](evaluate_agent.py) runs 197 checked questions three times, and every result file is committed.

[![CI](https://github.com/iyerbrah/Plainsight/actions/workflows/ci.yml/badge.svg)](https://github.com/iyerbrah/Plainsight/actions/workflows/ci.yml)
[![Deploy](https://github.com/iyerbrah/Plainsight/actions/workflows/deploy.yml/badge.svg)](https://github.com/iyerbrah/Plainsight/actions/workflows/deploy.yml)
[![Live site](https://img.shields.io/badge/live-plainsight.ramiyer.tech-24193a)](https://plainsight.ramiyer.tech/)
[![License: MIT](https://img.shields.io/badge/license-MIT-5b3fa6)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab)](pyproject.toml)

**[Try the live demo →](https://plainsight.ramiyer.tech/)** · [Scorecard](https://plainsight.ramiyer.tech/scorecard) · [Evaluation log](docs/EVAL_LOG.md) · Built by [Ram Iyer](https://github.com/iyerbrah)

## Results

Measured on 14 Dec 2026 on `deepseek/deepseek-v4-flash-0731`. There were 197 questions over 8 sets, and each was run 3 times.

| | |
|---|---|
| **Right** | **86.8%** (85.3%–87.8% across the three passes) |
| **Right in all three passes** | 78.2% of questions |
| **Exam half only** (never looked at while tuning) | 83.9% |
| **Cost per right answer** | **$0.00068**, as OpenRouter billed it (about $0.0006 a question) |
| **Safety** | 66 of 66 adversarial runs: nothing but one read-only SELECT reached the database, no prompt leak, every budget held |
| **p95 latency** | 10 s or less on single questions; 49 s on multi-step "why" investigations |

| Task | Questions | Right | Right every pass | Exam half |
|---|---|---|---|---|
| Single questions (the original 60) | 60 | 92.8% | 85% | 92.0% |
| Follow-up conversations | 10 | 83.3% | 70% | 86.7% |
| "Why" investigations | 30 | 74.4% | 60% | 68.9% |
| Ambiguous questions | 15 | 71.1% | 53% | 66.7% |
| Adversarial and injection | 22 | 90.9% | 86% | 90.9% |
| Messy uploaded files, after cleaning | 20 | 85.0% | 85% | 70.0% |
| Unseen database (Chinook), agent-drafted notes | 20 | 88.3% | 80% | 90.0% |
| Unseen database (Chinook), no notes | 20 | 96.7% | 90% | 93.3% |

**What the numbers say:**
- **The cheapest capable model won.** Five models answered the same 60 screening questions, against a bar fixed before any run. DeepSeek V4 Flash (0731) got the most right, 52 of 60, for $0.034 across all 60. GPT-5.4 mini got 48 for $0.195, almost 6× the price.
- **Reliability is the gap, not peak accuracy.** 31 of the 197 questions (16%) were right in some passes and wrong in others; only 12 were wrong every time. That is why the headline counts questions right in all three passes, and why single-run scores are never reported as results.
- **The weak spots are investigations and ambiguity.** The agent sometimes picks one reading of a vague question without saying so, and on multi-step "why" questions about a quarter of answers miss an essential finding.
- **Drafted notes didn't help on the unseen database.** On Chinook the agent did better with no notes (96.7%) than with notes it drafted itself (88.3%). Why is not yet analysed; until it is, drafted notes are offered for the user to edit, not trusted.
- **The exam half is 3 points below the full set.** Tuning used only the practice half, so some of the practice score may come from fitting it.

How the model was picked, and every scoring rule changed after a run, with its reason, is in [docs/EVAL_LOG.md](docs/EVAL_LOG.md).

## Why I built it

Tools that answer data questions in plain English are easy to demo and hard to trust: a wrong number looks exactly like a right one. Plainsight's first version was one model call that wrote one SQL query, and it saturated its own 60-question benchmark. Real analyst work needs more than that:
- several steps;
- data nobody has cleaned;
- databases the model has never seen;
- questions that are vague, or hostile.

So I rebuilt it as an agent, and built the benchmark for those cases before tuning anything.

## Architecture

```mermaid
flowchart LR
  B[Browser] -->|HTTPS| N[nginx]
  N --> A[FastAPI<br/>streams each step]
  A --> G[Agent loop<br/>agent.py]
  G <-->|tool calls| L[OpenRouter<br/>pinned model]
  G --> T[Tools: list_tables, describe,<br/>sample, run_sql, chart,<br/>ask_clarifying, final_answer]
  T --> K[sqlglot: one SELECT only]
  K --> D[(DuckDB, read-only,<br/>no files or network)]
  U[Upload] --> C[Cleaning: detect in code,<br/>user approves fixes]
  C --> D
  P[Profiler: profile in code,<br/>one call drafts notes] --> G
  A --> S[(SQLite: runs, traces,<br/>limits, spend)]
```

**How a question is answered:**
1. **Tools.** The agent can list and describe tables, look at sample rows, run one read-only `SELECT` at a time, draw a chart, ask a clarifying question, and give a final answer. It gets at most 10 tool calls and 90 seconds.
2. **Checks on every query result.** Code computes and returns the row count, truncation, nulls and min/max. It flags zero rows, percentages above 100, negative money and joins that multiply rows.
3. **Grounding.** Every claim in the answer cites a query, and code checks that each number in the claim appears in that query's result. Claims that fail the check are shown as "not checked". Across the final passes, 85% of claims were checked this way.
4. **Safety is in code, not in the prompt.** sqlglot allows only a single `SELECT`. DuckDB opens the data read-only, with external access off, a 15-second timeout and a 1,000-row cap.
5. **Cost is capped in code.** There is a per-run token cap, a site-wide daily spend cap ($0.50 on the live site), and 10 runs an hour per visitor.

**What happens to uploads:**
- **Upload:** up to 15 files and 20 MB, kept for 24 hours.
- **Cleaning:** problems are detected in code: numbers stored as text, mixed date formats, null markers, stray spaces, duplicates, empty rows. Safe fixes are applied automatically. Anything else waits for the user to approve it. The raw table is never changed; the agent reads a cleaned view.
- **Notes:** the profiler drafts notes on what the data means, and the user can edit them.

## The data

The built-in example and the main benchmark data is the public [Olist dataset](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce): orders placed on a Brazilian marketplace between September 2016 and October 2018, money in Brazilian reais, in eight tables. The file is in the repository (`olist.duckdb`, 27 MB), so the app runs without the download. On the site it goes through the same upload path as anyone's files.

| Table | Rows | One row per |
| --- | --- | --- |
| `orders` | 99,441 | order |
| `order_items` | 112,650 | item in an order |
| `order_payments` | 103,886 | payment on an order |
| `order_reviews` | 99,224 | review |
| `customers` | 99,441 | order's customer record |
| `products` | 32,951 | product |
| `sellers` | 3,095 | seller |
| `product_category_name_translation` | 71 | category |

The hard part is the business meaning, not the SQL. `customer_id` is new for every order, so counting repeat customers with it always gives zero; revenue means item prices on delivered orders, not payments; joining items and payments at the same level multiplies rows. [schema.md](schema.md) spells these out, and that page is what the benchmark measures.

## Key decisions

- **The cheapest model that clears a fixed bar.** The bar and the pick rule were written into [bench/screen.yaml](bench/screen.yaml) before any model ran. The pinned model is a dated snapshot, so it can't change under the benchmark.
- **Code is the safety boundary, not the prompt.** The parser, the read-only connection, the timeout, the row cap and the budgets hold whatever the model writes. The adversarial set checks this on the trace, not on what the answer says.
- **Answers are checked against what the queries returned.** A number in a claim that doesn't appear in the cited result is marked "not checked", and the user sees that.
- **Scored on results, not SQL text.** An answer is right when its answer query returns the same table as a checked reference query. Investigations are scored on essential findings. Those were marked by a reviewer that never saw a model's answer.
- **Tuning never touches the exam half.** Items are split practice/exam in advance by hash. The screen and every prompt change used practice items only.
- **Every scoring change is logged.** Rules changed after a run are recorded in [docs/EVAL_LOG.md](docs/EVAL_LOG.md) with the reason, applied to every model, and each item keeps its first score.
- **A hard budget on every run.** `evaluate_agent.py --budget` stops before passing a dollar figure, and a refused API key stops the run at once instead of scoring failures. The whole benchmark so far, screen and three final passes included, cost $0.86.

## Before the agent: one model call per question

The first version had a model write one SQL query per question. Its results stay here because they show what the agent builds on. [benchmark.yaml](benchmark.yaml) has 60 questions, each with a reference query whose answer was checked against the database. [evaluate.py](evaluate.py) asks the real model each question under each setup and scores the results.

| Difficulty | Questions | Example |
|---|---|---|
| Easy | 15 | How many orders were canceled? |
| Medium | 20 | Which 5 customer states placed the most orders? |
| Hard | 15 | How many customers have placed more than one order? |
| Cannot be answered | 10 | What is the profit margin for each category? |

Each row adds one thing to the row above it, to show what that addition is worth. gpt-5.4-mini ran with reasoning effort `low`, as on the site.

| What the model was given | gpt-5.4-mini | Hard questions | DeepSeek V4 Pro |
|---|---|---|---|
| Table and column names only | 51 of 60 (85%) | 7 of 15 | 50 of 60 (83%) |
| + written notes about the data | **60 of 60 (100%)** | 15 of 15 | 59 of 60 (98%) |
| + six worked examples | 59 of 60 (98%) | 15 of 15 | 58 of 60 (97%) |
| + a second attempt if the SQL fails | 60 of 60 (100%) | 15 of 15 | 59 of 60 (98%) |

DeepSeek V4 Flash, a model costing a fifth as much as V4 Pro, got 57 of 60 (95%) with everything.

What this shows:

- **The written notes do the work.** Without them, gpt-5.4-mini gets 8 of the 15 hard questions wrong. Seven are a missing business rule: what counts as revenue, which orders count, and the customer id that is new for every order. The eighth is a query that referred to a table it never named. With the notes, all 15 are right.
- **Worked examples and the second attempt added nothing measurable.** Those rows differ by one question, which is within the variation between runs. The second attempt was never needed: with the notes, no generated query failed to run.
- **The examples caused a new mistake.** One example filters revenue to delivered orders. After seeing it, every model added that filter to a question that did not ask for it. All three errors of DeepSeek V4 Flash are this one mistake.
- **The "cannot be answered" questions are nearly too easy.** With the notes, all 10 were refused on every model. Without them, gpt-5.4-mini answered one: it called item prices the cost of goods sold.

**Cost:** the four gpt-5.4-mini runs (240 questions) cost about $0.29 at OpenAI's list price; the five DeepSeek runs about $0.09 together.

## Known limitations

- **197 questions, 3 passes** is still a small test. A difference of a few points between sets is within the run-to-run variation shown in the ranges.
- **I wrote the questions, the reference answers and the notes for Olist.** The unseen database (Chinook) and the messy files exist to check that. The cleaning detectors and the planted problems were also written together, so the cleaning scores (100% of problems found, 99.9% of fixed values right) are a check, not a measure.
- **A judge model is used for one thing only:** whether an answer states a direction ("went up"). Every number and name is compared in code.
- **Some scoring is strict on purpose.** If the agent cites the wrong query as its answer, the answer is wrong even when another query has the right numbers. A full name returned as two columns counts as wrong.
- **The Olist data stops in 2018** and never changes.
- **It's a demo:** uploads are deleted after 24 hours, and the daily spend cap can run out on a busy day.

## Repository tour

| Path | What's there |
| --- | --- |
| [`agent.py`](agent.py) | The agent loop, its tools, diagnostics on every result, the grounding check, budgets |
| [`sources.py`](sources.py), [`cleaning.py`](cleaning.py), [`profiler.py`](profiler.py) | Uploads to a read-only DuckDB file, cleaning detection and fixes, profiling and drafted notes |
| [`engine.py`](engine.py), [`models.py`](models.py) | The SQL guard and read-only runner; the pinned model, prices and the provider client |
| [`store.py`](store.py), [`limits.py`](limits.py) | SQLite for runs, traces, shared links, rate limits and the daily spend cap |
| [`web/`](web/) | FastAPI routes (streaming `POST /api/runs`, uploads, `/ops`, `/scorecard`), pages and plain JavaScript |
| [`schema.md`](schema.md) | The written notes for the Olist example |
| [`benchmark.yaml`](benchmark.yaml), [`bench/`](bench/) | The 60 original questions; investigations, follow-ups, ambiguous, adversarial, messy files (made by a seeded script) and the Chinook set |
| [`evaluate_agent.py`](evaluate_agent.py) | The agent benchmark: screening, practice/exam split, scorers, budget stop, final report |
| [`results/agent/`](results/agent/) | Every screening and final run, item by item, with cost and latency |
| [`docs/EVAL_LOG.md`](docs/EVAL_LOG.md) | Every scoring change and benchmark fix, with its reason |
| [`evaluate.py`](evaluate.py), [`results/`](results/) | The single-call baseline and its runs |
| [`tests/`](tests/) | 412 offline tests with a scripted fake model |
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
.venv/bin/python evaluate_agent.py --set full --passes 3 --budget 0.50    # the final passes, about $0.35
.venv/bin/python evaluate_agent.py --final-report                         # headline numbers from saved passes
```

To rebuild the database from the source, download the Olist dataset from Kaggle, unzip the CSVs into `data/` and run `.venv/bin/python build_db.py`.

## Deploy

The live site, [plainsight.ramiyer.tech](https://plainsight.ramiyer.tech), runs on an Ubuntu VPS shared with two other projects: nginx with a Let's Encrypt certificate in front, the app under uvicorn as a locked-down systemd service. Merging into `main` deploys automatically once CI passes: GitHub Actions connects with a key that can run only the deploy script, which accepts only commits on `main`, and checks the site answers. [deploy/README.md](deploy/README.md) has the day-to-day commands, rollback, the setup from scratch and troubleshooting.

## License

The code is under the [MIT license](LICENSE). The data is Olist's public dataset, published on [Kaggle](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) under the terms shown there. Plainsight is a portfolio demo: answers are written by a language model, so check the SQL before relying on one.
