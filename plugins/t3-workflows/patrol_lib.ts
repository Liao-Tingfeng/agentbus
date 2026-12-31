/** Pure deterministic helpers for agentbus patrol workflows (0-LLM gatekeeping, breakers, review_tier routing). */

export type ReviewTier = "l0" | "l1" | "l2";

export interface ReviewRouteDecision {
  tier: ReviewTier;
  shouldInvokeModel: boolean;
  mode: "skip_l0" | "diff_fast_l1" | "redteam_cold_l2";
  model: string;
  thoughtLevel?: "high" | "medium" | "low";
  timeout: string;
}

export interface PendingTriggerEvent {
  id: string;
  event_key: string;
  event_type: "thread.run_settled" | "job.failed" | "job.succeeded" | "system.alert";
  project_id: string;
  scope: string;
  source: string;
  severity: string;
  summary: string;
  artifact_ref: string;
  payload: string;
  has_anomaly?: boolean;
  is_critical?: boolean;
  created_at: string;
}

export interface QuotaCheckResult {
  tripped: boolean;
  isFailClosedError: boolean;
  reason: string;
  summary: string;
}

export function resolveReviewTierRoute(rawTier: string | undefined | null): ReviewRouteDecision {
  const norm = String(rawTier ?? "l0").trim().toLowerCase();
  if (norm === "l2") {
    return {
      tier: "l2",
      shouldInvokeModel: true,
      mode: "redteam_cold_l2",
      model: "high-reasoning-reviewer",
      thoughtLevel: "high",
      timeout: "20 minutes",
    };
  }
  if (norm === "l1") {
    return {
      tier: "l1",
      shouldInvokeModel: true,
      mode: "diff_fast_l1",
      model: "fast-diff-reviewer",
      timeout: "8 minutes",
    };
  }
  return {
    tier: "l0",
    shouldInvokeModel: false,
    mode: "skip_l0",
    model: "",
    timeout: "",
  };
}

export function isTransientProviderFailure(topError: string, errorClass = ""): boolean {
  const s = `${errorClass} ${topError}`.toLowerCase();
  if (!s.trim()) return false;
  if (/(quota|billing|unauthorized|forbidden|invalid api key|rate.?limit)/.test(s)) return false;
  return /(provider-session-open-failure|econnreset|etimedout|socket hang up|network|502|503|504|temporarily unavailable)/.test(s);
}

export function evaluateQuotaGate(
  remainingShortPct: number | null,
  remainingWeeklyPct: number | null,
  minShortPct = 20,
  minWeeklyPct = 15,
  failClosed = true,
): QuotaCheckResult {
  if (remainingShortPct === null || remainingWeeklyPct === null) {
    return {
      tripped: failClosed,
      isFailClosedError: failClosed,
      reason: failClosed ? "Quota probe unavailable (fail-closed)" : "Quota probe unavailable (fail-open)",
      summary: "unavailable",
    };
  }
  const summary = `short=${remainingShortPct}%, weekly=${remainingWeeklyPct}%`;
  if (remainingShortPct < minShortPct || remainingWeeklyPct < minWeeklyPct) {
    return {
      tripped: true,
      isFailClosedError: false,
      reason: `Quota protection tripped (${summary}; thresholds ${minShortPct}%/${minWeeklyPct}%)`,
      summary,
    };
  }
  return { tripped: false, isFailClosedError: false, reason: "", summary };
}

export function classifyPatrolRoute(input: {
  pendingEvents: readonly PendingTriggerEvent[];
  humanGateTripped: boolean;
  quotaTripped: boolean;
  breakerTripped: boolean;
  threadBusy: boolean;
  isIdleUnchanged: boolean;
  hasMainAttention: boolean;
}): {
  hardStopGate23: boolean;
  runReadonlyTriage: boolean;
  runMainPatrol: boolean;
  zeroLlmAlertEvents: PendingTriggerEvent[];
} {
  const externalEvents = input.pendingEvents.filter((e) => e.event_type !== "thread.run_settled");
  const zeroLlmAlertEvents = externalEvents.filter(
    (e) => e.event_type === "job.failed" || e.event_type === "system.alert" || Boolean(e.has_anomaly) || Boolean(e.is_critical),
  );
  const hardStopGate23 = input.quotaTripped || input.breakerTripped;
  if (hardStopGate23) {
    return { hardStopGate23: true, runReadonlyTriage: false, runMainPatrol: false, zeroLlmAlertEvents };
  }
  const runReadonlyTriage = externalEvents.length > 0;
  const runMainPatrol = !input.humanGateTripped && !input.threadBusy && (!input.isIdleUnchanged || input.hasMainAttention);
  return { hardStopGate23: false, runReadonlyTriage, runMainPatrol, zeroLlmAlertEvents };
}

const FENCE_RE = /<<<\s*(?:END_)?UNTRUSTED_EVENT_DATA\s*>>>/gi;

export function formatUntrustedEventsBlock(events: readonly PendingTriggerEvent[], maxItems = 20): string {
  const scrub = (s: string) => String(s || "").replace(/\r?\n/g, " ").replace(FENCE_RE, "[FENCE]");
  const batch = events.slice(0, maxItems);
  const lines = batch.map((ev) => [
    `- [${ev.id}|${ev.event_type}|severity=${ev.severity}|has_anomaly=${Boolean(ev.has_anomaly)}|is_critical=${Boolean(ev.is_critical)}]`,
    "<<<UNTRUSTED_EVENT_DATA>>>",
    `source=${scrub(ev.source)} | key=${scrub(ev.event_key)} | ref=${scrub(ev.artifact_ref)}`,
    `summary=${scrub(ev.summary)}`,
    `payload=${String(ev.payload || "").replace(FENCE_RE, "[FENCE]")}`,
    "<<<END_UNTRUSTED_EVENT_DATA>>>",
  ].join("\n"));
  if (events.length > maxItems) {
    lines.push(`(${events.length - maxItems} additional events omitted in this batch)`);
  }
  return lines.join("\n\n");
}
