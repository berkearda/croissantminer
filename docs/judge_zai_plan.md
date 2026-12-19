# Judge on Z.AI's own API: check plan and costs

Written 19 December 2026, before any call to Z.AI. Nothing here has been run yet.

## Why

The leaderboard's judge is GLM-5 served by Z.AI through OpenRouter (all rows judged on 1 October 2026). OpenRouter
no longer offers Z.AI as a provider for `z-ai/glm-5`: in December 2026 judge requests returned HTTP 404 and nothing
was judged. Z.AI still serves the same model on its own API. `scripts/evaluate_system.py --judge-provider zai`
sends the same requests there. Its scores count on the leaderboard only if the check below passes.

## What the Z.AI judge sends

The same as the leaderboard judge, from the paper's judge module `scripts/judge_rerun_test88.py`, which is unchanged:
the v2-min system prompt and user prompt, temperature 0, at most 4,000 output tokens, the same answer parsing, 3 tries
per answer. Differences, all in `scripts/evaluate_system.py`:

| | Leaderboard judge (OpenRouter) | Z.AI API |
|---|---|---|
| Address | `https://openrouter.ai/api/v1/chat/completions` | `https://api.z.ai/api/paas/v4/chat/completions` |
| Model name | `z-ai/glm-5`, provider pinned to Z.AI, no fallbacks | `glm-5` |
| Reasoning | `reasoning: {effort: none}` | `thinking: {type: disabled}` |
| Token limit field | `max_completion_tokens: 4000` | `max_tokens: 4000` (Z.AI's name for it) |
| Reply check | model `z-ai/glm-5` and provider `Z.AI` | model `glm-5` |
| Key | `OPENROUTER_API_KEY` | `ZAI_API_KEY` |

Request format from Z.AI's API reference: https://docs.z.ai/api-reference/llm/chat-completion (read 19 December 2026).
Neither path sends `response_format`, as before.

A reply from another model is refused. With either provider, the run now stops at the first answer the judge fails on
(after its 3 tries). The verdicts so far are kept in the cache, nothing is scored, and a re-run sends only the
answers without a verdict. Before, a failed answer was recorded as "ERROR" and the run went on.

## Match check (run first)

Sample: all judged Responsible AI answers of Claude Sonnet 4.6 (single pass) on the 88 test papers: 1,124 answers,
with the gold and candidate strings and the verdicts stored on 1 October 2026 (the first run and the retry file for its
9 failed answers). With these stored verdicts the scorer gives RAI 0.6614490989385104, equal to
`leaderboard/leaderboard.csv` (checked with `--dry-run`).

Pass rule, fixed now:

1. Same verdict (1, 2 or 3) on at least **94%** of the 1,124 answers, and
2. Sonnet 4.6's RAI score moves by at most **0.015** either way.

If either part fails, stop: do not score any system with the Z.AI API judge.

Why these numbers. Both come from stored verdicts, with no calls:

- Same judge, same input. In 28 stored verdict files from GLM-5 at Z.AI through OpenRouter (the 25 re-judge runs of
  1 October and the 3 leaderboard rows judged on 2 October), 870 answers appear with the same paper, field, gold and
  candidate in two or more systems, so the judge saw them at least twice. Taking
  one pair per answer, the two verdicts agree on 96.2% (95.4% to 96.7% for answers longer than 50, 100 or 200
  characters). Agreement with a different setup was lower: GLM-5 on DeepInfra in May against GLM-5 at Z.AI 90.0%,
  GLM-5.2 against GLM-5 at Z.AI 93.3% (Sonnet 4.6, same cells). 94% sits between the two, about 3.9 standard errors
  below 96.2% for 1,124 answers. Most repeated answers are short (median 26 characters, against 234 for all
  answers), so 96.2% may be a little high for Sonnet 4.6's longer answers.
- RAI. Changing each of Sonnet 4.6's stored verdicts at random with the rates seen in those 870 pairs (10,000 draws,
  seed 20261219) moves RAI by 0.0062 on average, by at most 0.0101 in 95% and 0.0119 in 99% of draws. 0.015 is above
  that, and well below the 0.025 RAI shift (0.6872 to 0.6623) that counted as a changed judge on 1 October.

Command (the stored files are the project's 1 October check files, not in this repository):

```
python scripts/judge_match_check.py \
    rejudge_claude_sonnet_4_6_openrouter-zai-glm5_2026-10-01.parquet \
    rejudge_claude_sonnet_4_6_openrouter-zai-glm5_retry_2026-10-01.parquet \
    --system claude_sonnet_4_6 --out data/judged/_checks/judge_match_zai_claude_sonnet_4_6.parquet
```

It prints the agreement table, both numbers and PASS or FAIL (exit code 0 or 1).

## Scoring runs (only after PASS)

Each run needs the 88 test outputs of the system and a new result folder:

```
python scripts/evaluate_system.py leaderboard/qwen4-35b-a3b/outputs --name qwen4-35b-a3b --judge-provider zai
python scripts/evaluate_system.py OUTPUTS_SONNET_5_5 --name claude-sonnet-5.5 --judge-provider zai
python scripts/evaluate_system.py OUTPUTS_OPUS_5_5 --name claude-opus-5.5 --judge-provider zai
```

Run each with `--dry-run` first: it prints the number of answers to judge and the cost, and sends nothing.

## Price and cost

GLM-5 on Z.AI: US$1.00 per million input tokens, US$3.20 per million output tokens (cached input $0.20), from
https://docs.z.ai/guides/overview/pricing, read 19 December 2026. This is the price the leaderboard judge used.

Tokens per answer: 550.0 in and 43.6 out, the mean of the 1,124 stored Sonnet 4.6 verdicts (1 October). That is
US$0.00069 per answer. Answer counts: from `--dry-run` where outputs exist; for systems not yet run, the most any
system can have on test, 1,152 (Responsible AI cells with a non-empty gold value; the paper's systems had 764 to 1,124).

| Run | Answers | Cost (US$) |
|---|---|---|
| Match check, Sonnet 4.6 | 1,124 | 0.78 |
| Qwen4 35B-A3B (88 papers) | 1,067 | 0.74 |
| Claude Sonnet 5.5 (88 papers) | at most 1,152 | at most 0.79 |
| Claude Opus 5.5 (88 papers) | at most 1,152 | at most 0.79 |
| Total | at most 4,495 | at most 3.10 |

An answer the judge fails on is sent up to 3 times, and the run then stops, so failures add at most a few cents.
