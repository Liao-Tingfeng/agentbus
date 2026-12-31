/**
 * Minimal sanitized patrol workflow template wired to `agentbus` CLI.
 * Demonstrates:
 *   1. Deterministic 0-LLM Step 1 (`agentbus wake-and-snapshot --compact`)
 *   2. Gate 1 (human) / Gate 2 (quota) / Gate 3 (no-progress & failure breaker)
 *   3. Tiered review routing (`l0` skip / `l1` fast diff / `l2` cold-start red-team)
 *   4. Zero-cost skip when idle with no actionable diffs
 */

import { execFile } from "node:child_process";
import { promisify } from "node:util";
import {
  type PendingTriggerEvent,
  classifyPatrolRoute,
  evaluateQuotaGate,
  formatUntrustedEventsBlock,
  resolveReviewTierRoute,
} from "./patrol_lib.ts";

const execFileAsync = promisify(execFile);

export interface PatrolConfig {
  agentbusBin: string;
  baseDir: string;
  scopes: string;
  projectId: string;
  actor: string;
}

export interface WakeSnapshot {
  fp: string;
  projects: Array<{
    id: string;
    name: string;
    scope: string;
    status: string;
    steps: Array<{
      id: string;
      state: string;
      priority: string;
      review_tier: string;
      is_ready: boolean;
      text: string;
    }>;
  }>;
  woken_steps: Array<{ id: string; next_state: string; is_ready: boolean }>;
  pending_events: PendingTriggerEvent[];
  human_inbox_ids: string[];
  waiting_human_step_ids: string[];
}

export async function collectAgentbusSnapshot(cfg: PatrolConfig): Promise<WakeSnapshot> {
  const { stdout } = await execFileAsync(
    cfg.agentbusBin,
    [
      "--base-dir", cfg.baseDir,
      "wake-and-snapshot",
      "--scopes", cfg.scopes,
      ...(cfg.projectId ? ["--project-id", cfg.projectId] : []),
      "--actor", cfg.actor,
      "--compact",
    ],
    { timeout: 10_000 },
  );
  return JSON.parse(stdout) as WakeSnapshot;
}

export async function evaluatePatrolTick(
  cfg: PatrolConfig,
  runtime: {
    threadBusy: boolean;
    isIdleUnchanged: boolean;
    consecutiveFailures: number;
    remainingShortQuotaPct: number | null;
    remainingWeeklyQuotaPct: number | null;
  },
) {
  const snap = await collectAgentbusSnapshot(cfg);
  const humanGateTripped = snap.human_inbox_ids.length > 0 || snap.waiting_human_step_ids.length > 0;
  const quota = evaluateQuotaGate(runtime.remainingShortQuotaPct, runtime.remainingWeeklyQuotaPct);
  const breakerTripped = runtime.consecutiveFailures >= 2;

  const reviewTargets = snap.projects
    .flatMap((p) => p.steps.map((s) => ({ projectId: p.id, step: s, route: resolveReviewTierRoute(s.review_tier) })))
    .filter((x) => x.step.state === "needs_review" && x.route.shouldInvokeModel);

  const readyWoken = snap.woken_steps.filter((w) => w.next_state !== "waiting_human" && w.is_ready);
  const route = classifyPatrolRoute({
    pendingEvents: snap.pending_events,
    humanGateTripped,
    quotaTripped: quota.tripped,
    breakerTripped,
    threadBusy: runtime.threadBusy,
    isIdleUnchanged: runtime.isIdleUnchanged,
    hasMainAttention: readyWoken.length > 0 || reviewTargets.length > 0,
  });

  return {
    fp: snap.fp,
    route,
    quota,
    reviewTargets,
    untrustedEventsPrompt: route.runReadonlyTriage ? formatUntrustedEventsBlock(snap.pending_events) : "",
  };
}
