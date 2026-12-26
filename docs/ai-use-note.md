# AI-use note

**How AI was used.** Claude Code (Claude Opus 5.6) wrote the code, fictional data, tests and first drafts of these documents, from a detailed specification (`CLAUDE.md`) and the assessment brief. The running product uses Gemini, with Groq as fallback.

**Directed by the candidate.** The specification set the stack, the hybrid workflow, the rule that safety sits outside the model, the approval design and the scope. The candidate chose Gemini as primary and a lean one-page interface, and directed its simplification.

**How it was checked.** By the AI: automated tests with a deliberately misbehaving model, live evaluations, and a scripted browser check of the page.

**Weaknesses found and fixed**
- A vague complaint was rated low because dashboards looked healthy. It is now undetermined by rule.
- The model skipped the data-isolation test because the tool description did not list it.
- Next steps copied the runbook and repeated finished checks, yet every evaluation passed. The prompt was fixed and a check added.
- My prompt examples contained answers to a test case. They were replaced and the evaluation was rerun.
- The candidate found the page bloated. It was rebuilt around Problem, Why and Do next, then reviewed by a separate AI agent, which found that the first step and the main button disagreed.

**Candidate to confirm before submitting**
- [ ] I have read the code and can explain and change it.
- [ ] I ran the tests and the application myself.
- [ ] I agree with the trade-offs in the design note, especially blocking rollback on every flagged incident.
- [ ] Who wrote the specification, and how much AI helped with it: ____
