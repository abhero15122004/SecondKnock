# Evaluation

`run_eval.py` runs the agent on the 300 labelled conversations in `datasets/raw/sample_conversations.jsonl` (not in Git) and scores it. The agent, safety rules and exactly-once TMS logic are the real ones. The TMS and MongoDB are simulated in memory, so nothing is booked and neither needs to be running.

## Run it

From the repository root:

```powershell
# Free check of the rules and the pipeline, a few seconds
backend\.venv\Scripts\python.exe -m evaluation.run_eval --mode mock

# Real model: try 50 first, then all 300
backend\.venv\Scripts\python.exe -m evaluation.run_eval --mode live --limit 50
backend\.venv\Scripts\python.exe -m evaluation.run_eval --mode live
```

Live mode needs `OPENAI_API_KEY` and `OPENAI_MODEL` in `.env`, and is the default when the key is set.

| Option | Meaning |
|---|---|
| `--mode mock\|live` | Keyword script or OpenAI |
| `--dataset FILE` | Another labelled file, such as `evaluation/unseen_eval.jsonl` |
| `--limit N` | Only N conversations, spread over the file |
| `--concurrency N` | Conversations at a time (default 4). Lower it if OpenAI limits the rate |
| `--out`, `--report` | Where to write the JSON results and the Markdown report |
| `--input-price`, `--output-price` | USD per million tokens. Known for `gpt-4o-mini`; needed for other models |
| `--usd-inr` | Rupees per dollar (default 92.71, 23 December 2026) |

Each run replaces `evaluation/eval_report.json` and `docs/eval_report.md`. Another dataset gets its own files, for example `unseen_eval_report`, so the main report is safe.

## Datasets

| File | Contents |
|---|---|
| `datasets/raw/sample_conversations.jsonl` | The 300 supplied conversations. The agent was tuned on them |
| `evaluation/changed_mind_conversations.jsonl` | 22 customers who change their mind. Also tuned on |
| `evaluation/unseen_eval.jsonl` | 30 harder cases: mixed languages, vague times, Sundays, "my brother ordered it", STOP and discount wording |

The first live score of the unseen set was 29 of 30 (24 December 2026, [report](../docs/unseen_eval_report.md)). The one failure, a "don't call, just come" read as STOP, was fixed afterwards, so later scores on this file are no longer unseen. A case can set `now` to move its date, for example to a Saturday.

## Reading the results

- **Mock scores are not model scores.** The keyword script was written after reading this dataset. It shows what the agent's rules allow when every message is understood.
- **Outcome:** the last change made in the TMS, or else how the agent closed the last turn. `unresolved` means it was still asking for something.
- **Silent customers** (`no_reply`, 21 conversations) always count as correct, so use the number without them.
- **Details** are compared with what was sent to the TMS, or with what the agent understood if nothing was sent.
- **Cost** covers OpenAI tokens only. A rescue is a reattempt, address update or prepaid switch that the TMS accepted. The sandbox cannot show whether a parcel was later delivered.
- **Time:** messages are dated Tuesday, 22 December 2026, so the labelled days never fall on a Sunday, unless a case sets its own `now`.

## Privacy

Live mode sends masked text to OpenAI, as production does. Public landmarks stay readable, which needs legal approval (see the report). The results contain conversation ids, labels, matches and masked agent replies, but no customer messages or addresses.
