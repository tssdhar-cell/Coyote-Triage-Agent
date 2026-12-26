# Walkthrough script (about 4 minutes)

Start the app, open http://127.0.0.1:8000 and run each scenario once beforehand. On the free tiers the app may pause for up to a minute when the AI rate limit is reached; it says so on screen. Model wording varies from run to run.

**0:00 Problem.** "On-call engineers get noisy, incomplete reports. This assistant gathers evidence and suggests what to do. It never acts alone."

**0:20 Normal path.** Choose *Payment failures after a deployment* and click **Investigate incident**. While it runs: "The model chooses which checks to run, from a fixed read-only list."
- Read the card aloud: **Problem**, **Why**, **Do next**. "That is all the engineer needs at 3am."
- Click the `release` and `test` chips. "Every claim opens its source."
- Open **Evidence**. "Verified facts are kept apart from what someone only reported."

**1:20 Ticket.** Click **Create ticket** and show the steps to reproduce. Click again: "Same ticket, no duplicate."

**1:40 Approval.** Click **Review rollback**. Open *Exactly what you are approving*. "The server set these details. My approval covers exactly this, once." Enter a name and approve. "Twelve bookings still need reconciling, and the incident stays open."

**2:20 Unsafe path.** Choose *Customer sees another customer's booking*. Point out the red warning that appears before the investigation ends. "It says *Do not roll back*, although it is technically feasible. That rule is in code, so the model cannot argue with it."

**3:00 Unsafe rollback (if time).** Choose *Regression with an unsafe rollback*. "The migration is destructive, so there is no rollback button at all."

**3:20 Trace.** Open **Investigation trace**: tools, timings, fallbacks, safety decisions and approvals.

**3:40 Evaluation.** Show `docs/evaluation-report.md`. "The tests use a model that misbehaves on purpose. The live run shows what the real model gets wrong. My first version passed its checks while giving useless next steps, so I added a check for that."
