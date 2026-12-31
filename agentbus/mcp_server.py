"""MCP server exposing exactly 6 atomic tools (Facade + Command) over `BoardStore`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef]

from agentbus.store import BoardStore

ScopeLiteral = Literal["work", "research", "personal", "quant"]
ProjectStatusLiteral = Literal["blocked", "active", "review", "planned", "done", "archived"]
StepStateLiteral = Literal[
    "done",
    "active",
    "blocked",
    "waiting_human",
    "waiting_time",
    "needs_review",
    "planned",
    "cancelled",
]


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def create_mcp_server(base_dir: Path | str | None = None, *, store: BoardStore | None = None) -> _MCPServer:
    mcp = _MCPServer(
        "agentbus",
        instructions=(
            "Agent-Native task blackboard & coordination bus (SQLite WAL + code-enforced guards). "
            "Agents write via 6 atomic tools; humans observe read-only. "
            "Always specify explicit `scope`; put concise single-line titles in `text`/`human_action` and "
            "unlimited technical context/acceptance criteria in `spec`."
        ),
    )
    _store = store if store is not None else BoardStore(base_dir=base_dir)

    @mcp.tool()
    def board_read(
        scope: Literal["", "work", "research", "personal", "quant"] = "",
        project_id: str = "",
        for_agent: str = "",
        step_id: str = "",
        include_completed: bool = False,
        include_cancelled: bool = False,
        include_done: bool = False,
        include_spec: bool = False,
    ) -> str:
        """Read projects (with derived status, `done_count`, `max_concurrency`/`active_count`/`available_slots`, and step readiness), milestones, and open/acked inbox.

        Compact by default (`include_done=False`, `include_spec=False`) to save context tokens.
        Pass `step_id` to expand one step's full `spec`, or set `include_done=True` / `include_spec=True`.
        Note: `active_count` counts ONLY `state='active'` steps (`needs_review` does not consume concurrency slots).
        """
        try:
            return _dump(
                _store.read_board(
                    scope=scope,
                    project_id=project_id,
                    for_agent=for_agent,
                    step_id=step_id,
                    include_completed=include_completed,
                    include_cancelled=include_cancelled,
                    include_done=include_done,
                    include_spec=include_spec,
                )
            )
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    def board_upsert_project(
        id: str = "",
        name: str | None = None,
        track: str | None = None,
        scope: ScopeLiteral | None = None,
        status: ProjectStatusLiteral | None = None,
        goal: str | None = None,
        priority: int | None = None,
        max_concurrency: int | None = None,
        actor: str = "agent",
    ) -> str:
        """Create or PATCH-update a project.

        - Creating a new project REQUIRES explicit `scope` (never defaults into 'work').
        - Omitted (`None`) fields preserve stored values on updates.
        - `max_concurrency`: integer in `1..8` (default `1`), governing parallel `active` steps (`needs_review` excluded).
        - Active projects keep deterministic status derived from their steps; set terminal `done`/`archived` explicitly.
        """
        try:
            return _dump(
                _store.upsert_project(
                    id=id,
                    name=name,
                    track=track,
                    scope=scope,
                    status=status,
                    goal=goal,
                    priority=priority,
                    max_concurrency=max_concurrency,
                    actor=actor,
                )
            )
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    def board_upsert_step(
        project_id: str,
        text: str | None = None,
        human_action: str | None = None,
        state: StepStateLiteral | None = None,
        due_date: str | None = None,
        wake_at: str | None = None,
        spec: str | None = None,
        owner: str | None = None,
        artifact_ref: str | None = None,
        priority: Literal["p0", "p1", "p2"] | None = None,
        review_tier: Literal["l0", "l1", "l2"] | None = None,
        depends_on: list[str] | None = None,
        inbox_id: str = "",
        force: bool = False,
        sort_order: int | None = None,
        id: str = "",
        step_id: str = "",
        actor: str = "agent",
    ) -> str:
        """Create or PATCH-update a task step with code-enforced state-machine guards.

        - Identifier: pass `id` or its alias `step_id` (passing conflicting values raises an error).
        - PATCH semantics: omitted (`None`) fields preserve stored values (`''` clears strings/dates, `[]` clears `depends_on`).
        - Priority: `p0` (preempt), `p1` (default), `p2` (low).
        - Prerequisites (`depends_on`): same-scope step IDs; validated for existence, no cycles, anti-preemption (`active` blocked while unmet unless `force=True`), and downstream cancel protection. Returns `unmet_deps` and `unmet_dep_details`.
        - Review gate (`review_tier`): `l0` (tests only), `l1` (fast diff review), `l2` (cold-start deep red-team). Upward upgrade is always allowed; `l1`/`l2` block skipping `needs_review`, self-approval (`actor == owner` or generic `'agent'`), and owner self-downgrade unless `force=True`.
        - Inbox auto-link (`inbox_id`): optional same-scope inbox ID; moving step to `active` auto-acks (`open->acked`), moving to `done` auto-resolves (`done`) atomically.
        - Returns the step plus compact `project_open_summary` for instant situational awareness.
        """
        try:
            return _dump(
                _store.upsert_step(
                    project_id=project_id,
                    text=text,
                    human_action=human_action,
                    state=state,
                    due_date=due_date,
                    wake_at=wake_at,
                    spec=spec,
                    owner=owner,
                    artifact_ref=artifact_ref,
                    priority=priority,
                    review_tier=review_tier,
                    depends_on=depends_on,
                    inbox_id=inbox_id,
                    force=force,
                    sort_order=sort_order,
                    id=id,
                    step_id=step_id,
                    actor=actor,
                    include_project_summary=True,
                )
            )
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    def inbox_post(
        to_agent: str,
        text: str,
        kind: Literal["handoff", "blocker", "review", "decision", "action"] = "handoff",
        project_id: str = "",
        scope: ScopeLiteral | None = None,
        priority: Literal["p0", "normal"] = "normal",
        from_agent: str = "agent",
        artifact_ref: str = "",
        due_date: str = "",
        idempotency_key: str = "",
    ) -> str:
        """Post an async handoff/blocker/review to an agent, or a human action/decision/ad-hoc todo to `'human'`.

        - Standalone ad-hoc human todo: set `to_agent='human'`, omit `project_id`, and pass explicit `scope`
          (and optional `due_date='YYYY-MM-DD'` to appear in the upcoming schedule alongside project milestones).
        - Privacy lock: inherits scope from `project_id`; if `project_id` is omitted, explicit `scope` is mandatory.
        - Work compact guard: when `to_agent='human'` and `scope='work'`, `text` must be single-line action-first (`<=16` visual width, no `[...]` prefix).
        """
        try:
            return _dump(
                _store.post_inbox(
                    to_agent=to_agent,
                    text=text,
                    kind=kind,
                    project_id=project_id,
                    scope=scope,
                    priority=priority,
                    from_agent=from_agent,
                    artifact_ref=artifact_ref,
                    due_date=due_date or None,
                    idempotency_key=idempotency_key,
                )
            )
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    def inbox_resolve(
        id: str,
        status: Literal["acked", "done", "open"] = "done",
        note: str = "",
        actor: str = "agent",
    ) -> str:
        """Mark an inbox item as `'acked'` (visible in `board_read`), `'done'` (closed), or `'open'`."""
        try:
            return _dump(_store.resolve_inbox(id=id, status=status, note=note, actor=actor))
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    def board_history(
        since_days: int = 7,
        scope: Literal["", "work", "research", "personal", "quant"] = "",
    ) -> str:
        """Query completed steps and immutable audit events over the last N days."""
        try:
            return _dump(_store.read_history(since_days=since_days, scope=scope))
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    _enforce_strict_tool_schemas(mcp)
    return mcp


def _enforce_strict_tool_schemas(mcp: _MCPServer) -> None:
    """Reject unknown extra parameters on all 6 MCP tools (both runtime validation and JSON Schema)."""
    tm = getattr(mcp, "_tool_manager", None)
    if tm is None or not hasattr(tm, "list_tools"):
        return
    for tool in tm.list_tools():
        arg_model = getattr(getattr(tool, "fn_metadata", None), "arg_model", None)
        if arg_model is not None and hasattr(arg_model, "model_config") and hasattr(arg_model, "model_rebuild"):
            arg_model.model_config = {**arg_model.model_config, "extra": "forbid"}
            arg_model.model_rebuild(force=True)
        if isinstance(getattr(tool, "parameters", None), dict):
            tool.parameters["additionalProperties"] = False


def run_mcp_server(base_dir: Path | str | None = None) -> None:
    create_mcp_server(base_dir=base_dir).run()


if __name__ == "__main__":
    run_mcp_server()
