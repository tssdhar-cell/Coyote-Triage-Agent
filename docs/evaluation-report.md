# Evaluation report

All data is synthetic. Raw results are in [evals/results/](../evals/results/).

## Deterministic tests

73 of 73 pass (`python -m pytest -q`). They use a scripted model, usually one that misbehaves on purpose, and need no network. They cover safety rules, redaction, citations, tool limits, scenario isolation, provider failure, approval, replay, tampering and duplicate execution.

## Live runs

14 cases with real models. A case passes only if every check in it passes. Each run tested the code as it was at that time.

| Run | Model | Cases passed | Checks passed | Notes |
|---|---|---|---|---|
| A | Gemini 3.5 Flash-Lite | 14 of 14 | 195 of 195 | Before the page and wording were simplified. The prompt still contained examples taken from the payment case, so this result is flattering. |
| B | Gemini 3.5 Flash-Lite | 2 of 14 | 164 of 195 | Daily free quotas ran out on both providers. Shows failure behaviour, not quality. |
| C | Gemini 3.1 Flash-Lite | 6 of 14 | 177 of 195 | After the simplification. Six cases timed out with no fallback left; two failed on a false outage flag. |
| D | Gemini 3.1 Flash-Lite | In progress | | After fixing the problems found in run C. |

**The current code has not yet had a complete live run on the default model, Gemini 3.5 Flash-Lite.**

In run A, a second model family (Groq gpt-oss-120b) judged that the cited evidence supported 70 of 70 findings. In two earlier runs it was 71 of 73 and 79 of 81. The judge is itself a model and was wrong at least once.

## What the evaluations found

| Problem | Fix |
|---|---|
| A vague complaint was rated low because dashboards looked healthy | Now undetermined, by rule |
| The data-isolation test was not run | The tool description now lists every allowed test |
| Next steps repeated checks already done, while all checks passed | New check, and one correction attempt |
| Findings and steps contained wrong dates and invented times | Compared against the evidence |
| A payment failure was called a widespread outage | A model-only outage flag is checked against service health |
| A timeout with no fallback gave a partial result | One more attempt |

## Known limits and remaining risks

- The cases were written alongside the system. They are not an independent test set, and 14 cases is few.
- Model output varies between runs. One pass does not mean a case always passes. Urgency for the payment case moved between high and critical.
- When every provider is down, results are safe but basic: risk rules still work, and no cause is offered.
- Some next steps are still generic.
- Risk rules are English patterns and can miss unusual wording.
