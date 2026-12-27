# Design note

**Goal.** Cut the time between an incident report arriving and an on-call engineer making a safe, informed decision. The user is that engineer, probably tired and possibly unfamiliar with the service.

**Scope.** One report in, one evidence-backed assessment out, plus three mock actions (ticket, page, rollback). Not in scope: resolving incidents, ongoing incident management, real integrations, login, vector search.

**Why a hybrid workflow.** A fully autonomous agent is hard to bound and test. A fixed pipeline cannot decide what is worth checking next. So LangGraph runs fixed steps around one loop, in which the model picks from allowlisted read-only tools, up to eight calls, four rounds and 90 seconds.

| Decided by rules | Assisted by AI | Decided by people |
|---|---|---|
| Redaction, risk-flag floor, minimum urgency | First classification | Creating a ticket (click) |
| Confirmed duplicates | Which tools to run next | Paging someone (approval) |
| Citation validity, limits on cause confidence | Findings, causes, next steps | Rollback (approval) |
| Rollback feasibility and which actions are allowed | Suspected duplicates | Resolving or downgrading (outside this tool) |

**Grounding.** Every record has an ID and a kind: reported, observed or reference. Findings must cite observed evidence. Invalid citations get one correction attempt, then are removed with a visible warning. Past incidents alone cannot support a cause. A release cannot be blamed with confidence if the service was already unhealthy before it.

**Safety.** The model only returns text and tool requests; it has no route to an action. Risk flags are the union of rules, evidence and model, so a model mistake can only make the tool more cautious. The exception is a model-only outage flag, which is checked against measured service health. The backend builds action parameters, and an approval is bound to their hash, works once and expires. A database constraint stops double execution.

**Evaluation.** Deterministic tests use a scripted model that misbehaves on purpose, which proves safety does not depend on model quality. A separate live run over the evaluation cases measures model quality, with assertions first and a second model family as a judge of citation support. Five cases adapted from the public [RCAEval](https://github.com/phamquiluan/RCAEval) failure set check that it names the service at fault, not just the one reported. See the [evaluation report](evaluation-report.md).

**Trade-offs**
- *Rollback is blocked for every flagged incident*, even when it might be the right fix, such as a leaky release. I chose the strict reading of the brief; the incident owner can still roll back outside the tool.
- *Risk patterns lean towards false alarms.* A needless escalation costs less than a missed breach.
- *Gemini 3.5 Flash-Lite is primary, with Groq gpt-oss-120b as fallback.* Groq is cheaper per token, but its free tier allows only 8K tokens a minute. Flash-Lite was picked on cost, speed and availability. Larger Gemini models were slow or overloaded when tried, and their quality was not compared.
- *Keyword search instead of embeddings*, because there are 15 documents.
- *Known weakness:* the assistant can name the right service but still suggest paging another team first, as in evaluation case EVAL-15. A person approves every page.

**For production.** Single sign-on and role-based approval, with a second approver for rollback; real read-only connectors with their own credentials; a durable job queue; stronger personal-data detection; an audit log that cannot be edited; and an evaluation set grown from real, reviewed incidents, run on every prompt or model change.
