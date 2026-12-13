# Evaluation log

Every change to how answers are scored, and every benchmark item changed after a model run, is
recorded here with its reason. Changes apply to every model alike. Saved answers are re-scored with
the new rule rather than run again, and each item keeps its first score as `correct_as_run`.

## 13 Dec 2026: fixes after the 10-item smoke run (deepseek-v4-flash)

- **Upload limit raised from 10 to 15 files.** The held-out Chinook database is 11 CSVs and failed
  to upload.
- **inv01 accepts all orders as well as delivered ones.** The question asks about "the number of
  orders", and the notes have no rule that this means delivered orders. Each extra reading has its
  own checked query (`also:` in `bench/investigations.yaml`).
- **The judge got room to answer.** With a 5-token cap, a reasoning model spent every token thinking
  and returned nothing, which was read as "no". An empty reply is now an error, not a "no".
- **The judge checks direction only.** It is asked whether the answer states the same direction of
  change, so an answer that compares April with August, instead of June with August, still counts.

## 14 Dec 2026: the first 60-item screen

**What happened.** A first run lost its OpenRouter key partway through (401 "User not found"), and
those failures were scored as wrong answers. That run was discarded and never committed. The runner
now stops as soon as the provider refuses the key. It also sets aside any run where more than 10% of
items failed to run.

**Gemini 2.5 Flash-Lite left out.** See `results/agent/screen_excluded.json`. It returns empty
replies with the agent's real system prompt.

**Scoring fix: a longer ranking answers a top-N question.** When the reference query ends in `LIMIT n`
("which city has the most customers?"), an answer that shows the full ranking with the right rows
first now counts. Before, a correct answer was marked wrong because its table had more rows.

Examples from the run:
- mq13 answered "São Paulo, 609" with a 10-row ranking.
- adv22 answered "South, 6,200" with all three regions.
- ho11 answered "MPEG audio file, 3,034" with all five media types.

The saved answers of all five models were re-scored with this rule:

| Model | Right, as run | Right, re-scored |
|---|---|---|
| deepseek-v4-flash-0731 | 43/60 | 48/60 |
| deepseek-v4-flash | 40/60 | 45/60 |
| gpt-5.4-mini | 43/60 | 43/60 |
| qwen3.7-flash | 37/60 | 41/60 |
| gpt-5.4-nano | 35/60 | 35/60 |

**Kept strict on purpose: the answer query.** The agent names one query as its answer, and the site
shows that query's table. When it names the wrong one, the answer counts as wrong even if another
query has the right numbers. That is a real defect a user would see.

Example: for amb01, deepseek-v4-flash stated the 2017 revenue but named the order-count query.

**Open: investigations.** An investigation passes only if every finding is stated, and some findings
are details the question doesn't ask for. For example, inv03 asks whether late deliveries get worse
reviews and also requires the share of 1-star reviews. No model passes more than 5 of 10. Not changed
yet; see the next entry once it's decided.
