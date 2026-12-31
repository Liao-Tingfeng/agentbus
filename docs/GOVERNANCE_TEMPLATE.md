# Multi-Agent Governance Template

Drop the snippets below into your global agent instructions (e.g., `CLAUDE.md`, `GEMINI.md`, or `.cursorrules`) to align all coding agents around `agentbus`.

---

## 1. Task Blackboard Protocol

- **Register before coding**: For any non-trivial task (>2 minutes or modifying code/data), call `board_upsert_step(state="active")` first (reuse `step_id` when resuming). Update state immediately on completion, blockers, review handoff, or human decisions.
- **Queue discipline**: Work strictly in priority order (`p0` preempt > `p1` default > `p2` queued) and respect `depends_on` prerequisites (`is_ready=True`). Never start a dependency-locked step without explicit justification and `force=True`.
- **Human vs. agent layer**:
  - Keep `text` and `human_action` concise, action-first, and plain-language (for `work` scope: `text <= 20`, `human_action <= 16` visual width).
  - Put full implementation plans, benchmarks, commit SHAs, and acceptance criteria into unlimited `spec` and `artifact_ref`.
- **Scope isolation**: Always pass explicit `scope` (`work` / `research` / `personal`; optional domain-specific compatibility scopes such as `quant` are also supported by `guards.py`). Never mix personal items into `work`.

## 2. Three-Tier Review Gate (`review_tier`)

Lock `review_tier` when dispatching a step — do not guess after implementation:

| Tier | When to Use | Workflow |
|---|---|---|
| **`l0`** | Small bugfixes, docs, config tweaks, single-file edits | Automated unit tests pass → mark `done` directly. |
| **`l1`** | Multi-file features, CLI/API changes, refactors | Submit `needs_review` → independent fast reviewer audits incremental `git diff` + tests → independent `actor` signs off `done`. |
| **`l2`** | Security boundaries, schema migrations, irreversible/production changes, public releases | Submit `needs_review` → cold-start isolated red-team reviewer (zero shared memory, denied context hook) audits end-to-end → independent `actor` signs off `done`. |

**Hard rules enforced by `agentbus` code**:
- Upgrading `review_tier` (`l0 -> l1 -> l2`) is always allowed.
- Owners cannot self-downgrade `review_tier`, skip `needs_review`, or self-approve (`actor == owner` or generic `actor="agent"`).

## 3. Three-Element Task Dispatch

When a coordinator agent dispatches work to an execution agent, provide only three crisp elements (never micromanage implementation lines):

1. **Goal**: What user or system outcome must be achieved (reference `project_id` + `step_id` + `review_tier`).
2. **Non-Negotiable Boundaries**: Invariants, privacy rules, or files that must not be touched.
3. **Objective Acceptance Criteria**: Tests, metrics, or before/after baselines that prove completion.

## 4. Protecting Human Attention

- Default proactive updates to **1–3 plain sentences**: state only what is ready now, waiting for review, needs a decision, or carries concrete risk.
- Only create `waiting_human` steps or `to_agent="human"` inbox items when a human decision or external unblock is genuinely required — never duplicate routine in-progress engineering steps.
- When the human says **"stop / pause"**, halt all automated dispatches and background continuation until explicitly resumed.
