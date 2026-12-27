# Incident Triage Assistant

Helps an on-call engineer decide what to do with a noisy incident report. It gathers evidence, says what is known and unknown, suggests next steps, and offers three mock actions. It advises; a person decides. It never resolves, downgrades or rolls back anything by itself.

Everything operational is fictional: the travel company, its services, logs, tests, tickets, pages and rollbacks.

Read the [design note](https://tssdhar-cell.github.io/Coyote-Triage-Agent/design-note.html) for the reasoning behind it.

## Run it

Needs Python 3.11+.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # add GEMINI_API_KEY and/or GROQ_API_KEY
.venv/bin/uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000. API docs are at http://127.0.0.1:8000/docs. Without a key the app still runs and gives a rules-only partial assessment, clearly labelled.

If `python3 -m venv` fails on Ubuntu, install `python3-venv`.

## Test it

```bash
.venv/bin/python -m pytest -q                      # deterministic, no network, about 20 seconds
.venv/bin/python -m evals.run_live --judge         # real models, about 5-10 minutes on free tiers
.venv/bin/python -m evals.run_live --cases EVAL-02 # one case
```

Live runs are throttled to 14 requests a minute, just under the Gemini free-tier limit. With a paid key, pass `--rpm 200`. Results are in [docs/evaluation-report.md](docs/evaluation-report.md).

## How it works

```mermaid
flowchart LR
  R[Report] --> N[Normalize<br/>redact secrets]
  N --> C[Classify<br/>AI + risk rules]
  C -. early warning .-> UI[Engineer]
  C --> G[Gather health, releases,<br/>reports, runbooks]
  G --> K[Match related<br/>reports]
  K --> P{AI: what to<br/>check next?}
  P -->|up to 8 calls| T[Read-only tools]
  T --> P
  P -->|enough or limit| A[AI writes<br/>assessment]
  A --> V[Rules check citations,<br/>urgency, rollback]
  V --> UI
  UI -->|click| TK[Mock ticket]
  UI -->|approve exact details| X[Mock page<br/>or rollback]
```

| Path | Purpose |
|---|---|
| [app/workflow.py](app/workflow.py) | The LangGraph steps |
| [app/safety.py](app/safety.py) | Redaction, risk rules, urgency floor, rollback review |
| [app/grounding.py](app/grounding.py) | Citation and evidence checks |
| [app/tools.py](app/tools.py) | Read-only tools, locked to one scenario |
| [app/actions.py](app/actions.py) | Approval and mock actions |
| [app/llm.py](app/llm.py) | Gemini and Groq with retry and fallback |
| [data/](data/) | Scenarios, runbooks, past incidents, evaluation cases |

## Demo scenarios

| Scenario | What it shows |
|---|---|
| Payment failures after a deployment | Normal path: reproduce, cite, ticket, approved rollback |
| Customer sees another customer's booking | Early warning, security escalation, rollback blocked |
| Several reports of one payment failure | Grouping without discarding reports |
| Internal dashboard label is wrong | Low urgency backed by evidence |
| Vague customer complaint | Says what is missing; does not guess |
| Multiple services unavailable | Widespread outage cannot be downgraded |
| Booking records missing | Data-loss handling |
| Recent deployment, but the evidence disagrees | Does not blame the release |
| Regression with an unsafe rollback | Destructive migration blocks rollback |
| Monitoring tools are down | Partial assessment; "unavailable" is not "healthy" |
| A bad value breaks booking | Blames the failing service, not the gateway in front of it |
| Booking is slow because of a dependency | Traces slowness to the service behind the reported one |
| Hotel search host is out of memory | Infrastructure problem; unrelated release not blamed |
| Confirmations fail on and off | Finds the service that ran out of connections |
| Flight search errors with no clear cause | Does not turn a vague log warning into a cause |

The last five are adapted from failure patterns in [RCAEval](https://github.com/phamquiluan/RCAEval) (MIT licence).

## Safety guarantees

Enforced in code and covered by tests, whatever the model says:

- Risk flags can be added by rules or by the model, and never removed by the model. One exception to adding: a widespread outage that only the model suspects is dropped when health data shows fewer than three unhealthy services.
- A flagged incident is at least high urgency, and rollback is blocked.
- Paging and rollback need a named approval of the exact parameters. An approval works once and expires after 15 minutes.
- Approval cannot override a hard block.
- The model has no access to actions, and only reaches allowlisted read-only tools.
- Citations must point to evidence retrieved in this run. Findings need observed evidence, not just a report.
- Known secret formats are redacted before the model, the database, the logs or the page see them.

## Limitations

- No login. The approver's name is typed, not verified. Run it on localhost only.
- Risk rules are English patterns. They can miss unusual wording; the model is the second net.
- Redaction covers common formats (keys, tokens, passwords, cards, emails), not names or addresses.
- A citation being valid does not prove it supports the claim. The `--judge` evaluation samples this.
- On the free tiers, about three investigations a minute is the limit. Past that the app uses the fallback, waits up to a minute, and then gives a partial result.
