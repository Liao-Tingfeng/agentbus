"""Write-side Chain-of-Responsibility Poka-yoke guards for agentbus.

Every invariant is enforced in deterministic code rather than hoping agents remember long prompts:
  1. Scope & privacy isolation (no implicit default into 'work', no cross-scope depends_on).
  2. Declarative state-transition table & calendar date validation.
  3. DAG integrity (existence, no self-dep, DFS cycle check, anti-preemption, downstream deadlock guard).
  4. Review-tier gate (`l0`/`l1`/`l2`: upward upgrade always allowed; owner self-downgrade,
     review bypass, and self-approval / generic 'agent' sign-off blocked unless `force=True`).
  5. Optional display-width guard for compact E-Ink / work surfaces (reports exact width, limit, and excess).
"""

from __future__ import annotations

import re
from typing import Any

from agentbus.sanitize import (
    WORK_HUMAN_ACTION_MAX_WIDTH,
    WORK_HUMAN_INBOX_MAX_WIDTH,
    WORK_PROJ_NAME_MAX_WIDTH,
    WORK_PROJ_TRACK_MAX_WIDTH,
    WORK_STEP_TEXT_MAX_WIDTH,
    find_dependency_cycle,
    validate_iso_date,
    validate_wake_at,
    visual_width,
)

VALID_SCOPES = ("work", "research", "personal", "quant")
DEFAULT_WORK_SCOPES = ("work",)

# Canonical English-native project statuses (plus legacy Chinese compatibility aliases)
VALID_PROJECT_STATUSES = ("blocked", "active", "review", "planned", "done", "archived")
ACTIVE_PROJECT_STATUSES = ("blocked", "active", "review", "planned")
TERMINAL_PROJECT_STATUSES = ("done", "archived")

LEGACY_STATUS_TO_CANONICAL = {
    "待拍板": "waiting_human",
    "已阻塞": "blocked",
    "进行中": "active",
    "待验证": "review",
    "计划中": "planned",
    "已完成": "done",
    "已归档": "archived",
}

STATUS_LABELS = {
    "en": {
        "waiting_human": "Needs Human",
        "blocked": "Blocked",
        "active": "Active",
        "review": "In Review",
        "planned": "Planned",
        "done": "Done",
        "archived": "Archived",
    },
    "zh": {
        "waiting_human": "待拍板",
        "blocked": "已阻塞",
        "active": "进行中",
        "review": "待验证",
        "planned": "计划中",
        "done": "已完成",
        "archived": "已归档",
    },
}

VALID_STEP_STATES = (
    "done",
    "active",
    "blocked",
    "waiting_human",
    "waiting_time",
    "needs_review",
    "planned",
    "cancelled",
)
TERMINAL_STEP_STATES = ("done", "cancelled")

# Declarative step transition metadata
STATE_REQUIREMENTS: dict[str, dict[str, Any]] = {
    "waiting_time": {"requires_wake_at": True},
    "done": {"sets_completed_at": True, "clears_wake_at": True},
    "cancelled": {"sets_completed_at": True, "clears_wake_at": True},
}

VALID_STEP_PRIORITIES = ("p0", "p1", "p2")
STEP_PRIORITY_RANK = {"p0": 0, "p1": 1, "p2": 2}
DEFAULT_STEP_PRIORITY = "p1"

VALID_REVIEW_TIERS = ("l0", "l1", "l2")
REVIEW_TIER_RANK = {"l0": 0, "l1": 1, "l2": 2}
DEFAULT_REVIEW_TIER = "l0"

VALID_INBOX_KINDS = ("handoff", "blocker", "review", "decision", "action")
VALID_INBOX_PRIORITIES = ("p0", "normal")
VALID_INBOX_STATUSES = ("open", "acked", "done")

MIN_MAX_CONCURRENCY = 1
MAX_MAX_CONCURRENCY = 8
DEFAULT_MAX_CONCURRENCY = 1

_LEADING_BRACKET_PREFIX_RE = re.compile(r"^(?:【[^】]*】|\[[^\]]*\])")


def normalize_actor(val: Any) -> str:
    return str(val or "").strip().lower()


def normalize_project_status(raw: str | None, *, allow_virtual: bool = False) -> str:
    s = str(raw or "").strip()
    mapped = LEGACY_STATUS_TO_CANONICAL.get(s, s.lower())
    allowed = (*VALID_PROJECT_STATUSES, "waiting_human") if allow_virtual else VALID_PROJECT_STATUSES
    if mapped not in allowed:
        raise ValueError(f"Invalid project status '{raw}'; expected one of {VALID_PROJECT_STATUSES}")
    return mapped


def localize_status(canonical_status: str, locale: str = "en") -> str:
    loc = "zh" if str(locale or "").lower().startswith("zh") else "en"
    norm = LEGACY_STATUS_TO_CANONICAL.get(canonical_status, canonical_status.lower())
    return STATUS_LABELS[loc].get(norm, canonical_status)


def step_priority_rank(val: Any) -> int:
    return STEP_PRIORITY_RANK.get(str(val or DEFAULT_STEP_PRIORITY).strip().lower(), 1)


def guard_display_width(val: str, field_name: str, max_width: float, hint: str) -> None:
    """Enforce single-line visual width on compact work surfaces, reporting width/limit/excess clearly."""
    if "\n" in val or "\r" in val:
        raise ValueError(f"Work-scope {field_name} must be single-line (no newlines); {hint}")
    w = visual_width(val)
    if w > max_width:
        excess = w - max_width
        raise ValueError(
            f"Work-scope {field_name} visual width {w:g} exceeds limit {max_width:g} "
            f"(over by +{excess:g}; CJK=1.0, ASCII=0.5); {hint}"
        )


def validate_max_concurrency(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(
            f"Invalid max_concurrency {val!r}; expected integer in range {MIN_MAX_CONCURRENCY}..{MAX_MAX_CONCURRENCY}"
        )
    if val < MIN_MAX_CONCURRENCY or val > MAX_MAX_CONCURRENCY:
        raise ValueError(
            f"Invalid max_concurrency {val}; expected integer in range {MIN_MAX_CONCURRENCY}..{MAX_MAX_CONCURRENCY}"
        )
    return val


def guard_project_fields(
    *,
    name: str,
    track: str,
    scope: str,
    status: str,
    is_create: bool,
    name_provided: bool,
    track_provided: bool,
    max_concurrency: Any = DEFAULT_MAX_CONCURRENCY,
    enforce_work_width: bool = True,
) -> str:
    if not name:
        raise ValueError("Project name must be non-empty")
    if scope not in VALID_SCOPES:
        raise ValueError(f"Invalid scope '{scope}'; expected one of {VALID_SCOPES}")
    validate_max_concurrency(max_concurrency)
    canonical_status = normalize_project_status(status)
    if enforce_work_width and scope == "work":
        if is_create or name_provided:
            guard_display_width(
                name,
                "project.name",
                WORK_PROJ_NAME_MAX_WIDTH,
                "shorten project name for compact display and put full details in `goal`",
            )
        if track and (is_create or track_provided):
            guard_display_width(
                track,
                "project.track",
                WORK_PROJ_TRACK_MAX_WIDTH,
                "use a concise category label for `track`",
            )
    return canonical_status


def guard_step_enums(*, text: str, state: str, priority: str, review_tier: str) -> None:
    if not text:
        raise ValueError("Step text must be non-empty")
    if state not in VALID_STEP_STATES:
        raise ValueError(f"Invalid step state '{state}'; expected one of {VALID_STEP_STATES}")
    if priority not in VALID_STEP_PRIORITIES:
        raise ValueError(
            f"Invalid step priority '{priority}'; expected one of {VALID_STEP_PRIORITIES} "
            "(p0=high/preempt, p1=normal, p2=low)"
        )
    if review_tier not in VALID_REVIEW_TIERS:
        raise ValueError(
            f"Invalid review_tier '{review_tier}'; expected one of {VALID_REVIEW_TIERS} "
            "(l0=tests only, l1=fast diff review, l2=cold-start deep red-team)"
        )


def guard_step_dependencies(
    *,
    step_id: str,
    proj_scope: str,
    is_create: bool,
    depends_on_provided: bool,
    reparented: bool,
    final_depends_on: list[str],
    dep_states: dict[str, str],
    dep_scopes: dict[str, str],
    all_adjacency: dict[str, list[str]],
    prev_state: str | None,
    final_state: str,
    active_dependents: list[str],
    force: bool,
) -> tuple[list[str], list[dict[str, str]], bool]:
    """Validate DAG integrity, cross-scope privacy, anti-preemption, and downstream deadlock protection.

    Returns `(unmet_dep_ids, unmet_dep_details, forced_override)`.
    """
    if step_id in final_depends_on:
        raise ValueError(f"Step '{step_id}' cannot depend on itself")

    if final_depends_on and (is_create or depends_on_provided or reparented):
        missing = [d for d in final_depends_on if d not in dep_states]
        if missing:
            raise ValueError(f"Unknown prerequisite dependency step_id(s): {missing}")
        cross_scope = [f"{d}({dep_scopes[d]})" for d in final_depends_on if dep_scopes.get(d) != proj_scope]
        if cross_scope:
            raise ValueError(
                f"Cross-scope dependency forbidden: step in scope '{proj_scope}' cannot depend on {cross_scope}; "
                "prerequisites must share the same scope"
            )
        if is_create or depends_on_provided:
            cancelled_deps = [d for d in final_depends_on if dep_states.get(d) == "cancelled"]
            if cancelled_deps:
                raise ValueError(f"Cannot depend on cancelled step_id(s): {cancelled_deps}")
        cycle = find_dependency_cycle(step_id, all_adjacency)
        if cycle:
            raise ValueError(f"Dependency cycle detected: {' -> '.join(cycle)}")

    unmet_ids = [d for d in final_depends_on if dep_states.get(d) != "done"]
    unmet_details = [{"id": d, "state": dep_states.get(d, "missing")} for d in unmet_ids]
    forced = False

    if final_state == "active" and unmet_ids and (is_create or prev_state != "active" or depends_on_provided):
        if force:
            forced = True
        else:
            detail_str = ", ".join(f"{x['id']}({x['state']})" for x in unmet_details)
            raise ValueError(
                f"Cannot set step '{step_id}' to 'active': unmet prerequisite(s) [{detail_str}]; "
                "complete prerequisites first or pass force=True to override."
            )

    if not is_create and final_state == "cancelled" and prev_state != "cancelled" and active_dependents:
        if force:
            forced = True
        else:
            raise ValueError(
                f"Cannot cancel step '{step_id}': referenced as prerequisite by non-terminal step(s) "
                f"{active_dependents}; clear downstream depends_on first or pass force=True to override."
            )

    return unmet_ids, unmet_details, forced


def guard_review_tier(
    *,
    step_id: str,
    is_create: bool,
    prev_state: str | None,
    final_state: str,
    prev_review_tier: str | None,
    final_review_tier: str,
    prev_owner: str,
    final_owner: str,
    actor: str,
    force: bool,
) -> bool:
    """Enforce review_tier Poka-yoke gates. Returns True if `force=True` was used to override."""
    forced = False
    norm_actor = normalize_actor(actor)
    prev_owner_norm = normalize_actor(prev_owner)
    final_owner_norm = normalize_actor(final_owner)
    is_generic_actor = norm_actor in ("", "agent")

    # 1. Anti-downgrade (upward upgrade l0->l1->l2 is always allowed by any actor!)
    # Covers active, planned, needs_review, blocked, AND resurrecting from cancelled (blocks empty-owner & generic 'agent' downgrade)
    owner_norms = {x for x in (prev_owner_norm, final_owner_norm) if x}
    if (
        not is_create
        and prev_state != "done"
        and final_state != "cancelled"
        and prev_review_tier in ("l1", "l2")
        and REVIEW_TIER_RANK[final_review_tier] < REVIEW_TIER_RANK[prev_review_tier]
        and (is_generic_actor or not owner_norms or norm_actor in owner_norms)
    ):
        if force:
            forced = True
        else:
            raise ValueError(
                f"Cannot downgrade review_tier of step '{step_id}' from '{prev_review_tier}' to '{final_review_tier}' "
                f"as actor '{actor}' (owner='{prev_owner or final_owner}'); requires an explicit independent "
                "dispatcher/reviewer actor or force=True."
            )

    # 2. Anti-bypass & Anti-self-approval when transitioning into done
    if final_review_tier in ("l1", "l2") and final_state == "done" and prev_state != "done":
        if prev_state != "needs_review":
            if force:
                forced = True
            else:
                raise ValueError(
                    f"Review gate blocked for step '{step_id}' (review_tier='{final_review_tier}'): "
                    f"cannot transition directly from '{prev_state or 'new'}' to 'done'; "
                    "submit to 'needs_review' first or pass force=True to override."
                )
        elif (
            is_generic_actor
            or (prev_owner_norm and norm_actor == prev_owner_norm)
            or (final_owner_norm and norm_actor == final_owner_norm)
        ):
            if force:
                forced = True
            else:
                raise ValueError(
                    f"Self-approval forbidden for step '{step_id}' (review_tier='{final_review_tier}'): "
                    f"actor '{actor}' cannot self-approve or use generic 'agent'; require an explicit "
                    "independent reviewer/dispatcher/human actor or pass force=True to override."
                )

    return forced


def guard_step_dates_and_display(
    *,
    proj_scope: str,
    is_create: bool,
    prev_state: str | None,
    final_state: str,
    final_text: str,
    final_human_action: str,
    final_due: str | None,
    final_wake: str | None,
    text_provided: bool,
    human_action_provided: bool,
    enforce_work_width: bool = True,
) -> None:
    if final_due is not None:
        validate_iso_date(final_due, "due_date")
    if final_wake is not None:
        validate_wake_at(final_wake)

    if STATE_REQUIREMENTS.get(final_state, {}).get("requires_wake_at") and not final_wake:
        raise ValueError(
            "state='waiting_time' requires a valid wake_at (YYYY-MM-DD or YYYY-MM-DDTHH:MM(:SS)Z)"
        )

    if enforce_work_width and proj_scope == "work":
        if is_create or text_provided:
            guard_display_width(
                final_text,
                "step.text",
                WORK_STEP_TEXT_MAX_WIDTH,
                "shorten `text` for compact display and put detailed progress/parameters in `spec`",
            )
        if final_human_action and (is_create or human_action_provided):
            guard_display_width(
                final_human_action,
                "step.human_action",
                WORK_HUMAN_ACTION_MAX_WIDTH,
                "state only the short human action and put background in `spec`",
            )
        if (
            final_state == "waiting_human"
            and not final_human_action
            and visual_width(final_text) > WORK_HUMAN_ACTION_MAX_WIDTH
            and (is_create or prev_state != "waiting_human" or text_provided or human_action_provided)
        ):
            w = visual_width(final_text)
            excess = w - WORK_HUMAN_ACTION_MAX_WIDTH
            raise ValueError(
                f"Work-scope state='waiting_human' with text visual width {w:g} exceeds "
                f"{WORK_HUMAN_ACTION_MAX_WIDTH:g} (over by +{excess:g}; CJK=1.0, ASCII=0.5); "
                f"provide an action-first `human_action` <= {WORK_HUMAN_ACTION_MAX_WIDTH:g} and put background in `spec`"
            )


def guard_inbox_human_work_text(text: str, *, enforce_work_width: bool = True) -> None:
    if not enforce_work_width:
        return
    if _LEADING_BRACKET_PREFIX_RE.match(text):
        raise ValueError(
            "Work-scope human inbox `text` must start with the required action (no leading `[...]` / `【...】` status prefix); "
            "put error/status details in `artifact_ref` or the step's `spec`."
        )
    guard_display_width(
        text,
        "human inbox text",
        WORK_HUMAN_INBOX_MAX_WIDTH,
        "write only what the human must do and put details in `artifact_ref` or the related step's `spec`",
    )
