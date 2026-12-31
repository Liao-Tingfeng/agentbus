# Durable Workflow Patrol Templates (`plugins/t3-workflows`)

Optional TypeScript templates demonstrating how to pair `agentbus` with durable event-driven / scheduled agent patrols:

- **0-LLM Gatekeeper**: pure-code snapshot + diff check skips LLM completely when nothing changed.
- **Transient Disconnect Auto-Rescue**: automatically resumes a worker thread once per `latestRunId` on transient provider session failures (hard-capped by cooldown & circuit breakers).
- **3 Hard Circuit Breakers**:
  1. Human intervention gate (`waiting_human` or open `to_agent="human"` inbox -> fail-closed);
  2. Quota protection gate (fail-closed when autonomous mode is enabled);
  3. No-progress / consecutive-failure breaker (halts loops automatically).
- **Tiered `review_tier` Routing (`resolveReviewTierRoute`)**:
  - `l0` -> 0-LLM skip (unit tests only);
  - `l1` -> fast model incremental diff review;
  - `l2` -> cold-start high-reasoning red-team audit.
- **Prompt Injection Defense**: untrusted event payloads are wrapped in scrubbed `<<<UNTRUSTED_EVENT_DATA>>>` fences with deterministic post-triage floor enforcement.

Copy and customize `patrol_lib.ts` and `patrol_template.ts` for your workflow runtime.
