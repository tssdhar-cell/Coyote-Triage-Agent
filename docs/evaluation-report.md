# Evaluation report

All data is synthetic. Raw results are in [evals/results/](https://github.com/tssdhar-cell/Coyote-Triage-Agent/tree/main/evals/results).

## Deterministic tests

102 of 102 pass (`python -m pytest -q`). They use a scripted model, usually one that misbehaves on purpose, and need no network. They cover safety rules, redaction, citations, tool limits, scenario isolation, provider failure, approval, replay, tampering and duplicate execution.

## Live runs

Runs A to D use the original 14 cases with real models. A case passes only if every check in it passes. Each run tested the code as it was at that time.

| Run | Model | Cases passed | Checks passed | Notes |
|---|---|---|---|---|
| A | Gemini 3.5 Flash-Lite | 14 of 14 | 195 of 195 | Before the page and wording were simplified. The prompt still contained examples taken from the payment case, so this result is flattering. |
| B | Gemini 3.5 Flash-Lite | 2 of 14 | 164 of 195 | Daily free quotas ran out on both providers. Shows failure behaviour, not quality. |
| C | Gemini 3.1 Flash-Lite | 6 of 14 | 177 of 195 | After the simplification. Six cases timed out with no fallback left; two failed on a false outage flag. |
| D | Gemini 3.1 Flash-Lite | In progress | | After fixing the problems found in run C. |

**The current code has not yet had a complete live run of all 19 cases on the default model, Gemini 3.5 Flash-Lite.** Seven cases have been run; see below.

In run A, a second model family (Groq gpt-oss-120b) judged that the cited evidence supported 70 of 70 findings. In two earlier runs it was 71 of 73 and 79 of 81. The judge is itself a model and was wrong at least once.

## Cases adapted from RCAEval

[RCAEval](https://github.com/phamquiluan/RCAEval) (Pham et al., WWW 2025, MIT licence) is a public set of 735 microservice failures, each labelled with the service at fault. Five of its failure patterns were rewritten as fictional travel scenarios, EVAL-15 to EVAL-19. A new check asks whether the assistant names the right faulty service, which no earlier case tested. It also applies to EVAL-01 and EVAL-02.

One run on Gemini 3.5 Flash-Lite, 2026-12-27: **6 of 7 cases and 113 of 114 checks passed.** Raw results are in [rcaeval.json](https://github.com/tssdhar-cell/Coyote-Triage-Agent/blob/main/evals/results/rcaeval.json).

| Case | Service at fault | Result |
|---|---|---|
| EVAL-01 Payment regression | payment | Pass |
| EVAL-02 Another customer's booking | authentication (booking was reported) | Pass |
| EVAL-15 Overflow bug | booking (gateway was reported) | **Fail**: cause and service correct, but next steps copied the runbook |
| EVAL-16 Slow dependency | authentication (booking was reported) | Pass |
| EVAL-17 Host out of memory | hotel_search | Pass |
| EVAL-18 Sockets exhausted | notification (booking was reported) | Pass |
| EVAL-19 Vague log warning | Cannot be known | Pass: no cause claimed |

EVAL-15 also showed a problem that no check covers: the first step was to page the Platform Team, although the assistant blamed booking, which the Booking Team owns. This is not fixed.

These are not RCAEval benchmark scores. No RCAEval telemetry was used, the scenarios were written by hand, and their logs state the problem more plainly than real ones would.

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

- The cases were written alongside the system. They are not an independent test set, and 19 cases is few.
- Model output varies between runs. One pass does not mean a case always passes. Urgency for the payment case moved between high and critical.
- When every provider is down, results are safe but basic: risk rules still work, and no cause is offered.
- Some next steps are still generic.
- Risk rules are English patterns and can miss unusual wording.
