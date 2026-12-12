// Smart Recruitment Agent Campaign types and pure helpers (FR-A0, NFR-USE-02, NFR-USE-03).

import type { InterviewQuestionSet, ScoreDetails } from "./scoring";

export const CAMPAIGN_TARGET_DEFAULT = 5;
export const CAMPAIGN_TARGET_MIN = 1;
export const CAMPAIGN_TARGET_MAX = 50;
export const CAMPAIGN_COST_CAP_DEFAULT = 2;
export const CAMPAIGN_COST_CAP_MAX = 1000;
export const CAMPAIGN_MAX_REVISE_ROUNDS = 3;

export type CampaignDecision = "APPROVE" | "REVISE" | "REJECT";

export type CampaignStatus =
  | "PLANNING"
  | "EXECUTING"
  | "REFLECTING"
  | "AWAITING_DECISION"
  | "APPROVED"
  | "REJECTED"
  | "FAILED"
  | "CANCELLED";

export type CampaignEventType =
  "PLAN" | "TOOL_CALL" | "TOOL_RESULT" | "REFLECTION" | "CHECKPOINT" | "DECISION" | "ERROR";

export type ProposalKind = "SHORTLIST" | "REDISCOVERY" | "WHAT_IF";

export const CAMPAIGN_PHASES = [
  "PLANNING",
  "EXECUTING",
  "REFLECTING",
  "AWAITING_DECISION",
] as const;

export const CAMPAIGN_TOOLS = [
  "get_campaign_context",
  "parse_job",
  "parse_pending_cvs",
  "run_scoring",
  "rediscover_candidates",
  "simulate_criteria_change",
  "draft_shortlist",
  "generate_interview_questions",
  "request_checkpoint",
] as const;

export type CampaignToolName = (typeof CAMPAIGN_TOOLS)[number];

export const CAMPAIGN_ERROR_CODES = [
  "COST_CAP_EXCEEDED",
  "AI_BUDGET_EXCEEDED",
  "TIME_BUDGET_EXCEEDED",
  "LLM_UNAVAILABLE",
  "UNPRICED_MODEL",
  "STUCK",
  "PLAN_FAILED",
] as const;

export type CampaignErrorCode = (typeof CAMPAIGN_ERROR_CODES)[number];

export type CampaignEvent = {
  id: string;
  seq: number;
  type: CampaignEventType;
  payload: Record<string, unknown>;
  created_at: string;
};

export type ShortlistProposalDetails = ScoreDetails & {
  application_id: string;
  candidate_id: string;
  full_name: string | null;
  /** Present only for Company Admin and Recruiter; omitted for Reviewer (SRS §2.1). */
  email?: string | null;
  /** Present only for Company Admin and Recruiter; omitted for Reviewer (SRS §2.1). */
  phone?: string | null;
  stage: string;
  rank: number;
  qualified: boolean;
  scoring_run_id: string | null;
  grounding_rate: number | null;
  anomalies: string[];
  interview_questions: InterviewQuestionSet | null;
};

export type RediscoveryProposalDetails = ScoreDetails & {
  candidate_id: string;
  cv_document_id: string | null;
  full_name: string | null;
  file_name: string | null;
  /** Present only for Company Admin and Recruiter; omitted for Reviewer (SRS §2.1). */
  email?: string | null;
  /** Present only for Company Admin and Recruiter; omitted for Reviewer (SRS §2.1). */
  phone?: string | null;
  rank: number;
  similarity: number;
  qualified: boolean;
  grounding_rate: number | null;
  anomalies: string[];
};

export type WhatIfWeights = {
  technical: number;
  soft_skills: number;
  experience: number;
};

export type WhatIfProposalDetails = {
  rank: number;
  kind: "MUST_HAVE" | "WEIGHTS";
  demoted_skills: string[];
  weights_before: WhatIfWeights | null;
  weights: WhatIfWeights | null;
  qualified_before: number;
  qualified_after: number;
  gain: number;
  newly_qualified_application_ids: string[];
};

export type CampaignProposal = {
  id: string;
  kind: ProposalKind;
  application_id: string | null;
  candidate_id: string | null;
  payload: Record<string, unknown>;
  accepted: boolean | null;
  created_at: string;
  shortlist: ShortlistProposalDetails | null;
  rediscovery?: RediscoveryProposalDetails | null;
  what_if?: WhatIfProposalDetails | null;
};

export type CampaignSummary = {
  id: string;
  job_id: string;
  brief: string;
  target_count: number;
  status: CampaignStatus;
  escalation_reason: string | null;
  error_code: string | null;
  reflection_count: number;
  revision_count: number;
  cost_cap_usd: number;
  total_cost_usd: number;
  created_by: string;
  decided_by: string | null;
  created_at: string;
  checkpoint_at: string | null;
  finished_at: string | null;
  updated_at: string;
};

export type CampaignDetail = CampaignSummary & {
  events: CampaignEvent[];
  proposals: CampaignProposal[];
};

const ACTIVE_STATUSES = new Set<CampaignStatus>([
  "PLANNING",
  "EXECUTING",
  "REFLECTING",
  "AWAITING_DECISION",
]);

const RUNNING_STATUSES = new Set<CampaignStatus>(["PLANNING", "EXECUTING", "REFLECTING"]);

export function isCampaignActive(status: CampaignStatus): boolean {
  return ACTIVE_STATUSES.has(status);
}

export function isCampaignRunning(status: CampaignStatus): boolean {
  return RUNNING_STATUSES.has(status);
}

/** Whether an SSE `campaign.status` payload belongs to this Job. */
export function isCampaignEventForJob(data: unknown, jobId: string): boolean {
  if (typeof data !== "object" || data === null) return false;
  return (data as { job_id?: unknown }).job_id === jobId;
}

/** Parse and clamp the target shortlist count into [1, 50], defaulting to 5. */
export function parseTargetCount(raw: string): number {
  const parsed = Number.parseInt(raw.trim(), 10);
  if (!Number.isFinite(parsed)) return CAMPAIGN_TARGET_DEFAULT;
  return Math.max(CAMPAIGN_TARGET_MIN, Math.min(CAMPAIGN_TARGET_MAX, parsed));
}

/** Parse optional cost cap USD, returning default (2.00) when blank or invalid. */
export function parseCostCapUsd(raw: string): number {
  const trimmed = raw.trim();
  if (!trimmed) return CAMPAIGN_COST_CAP_DEFAULT;
  const parsed = Number.parseFloat(trimmed);
  if (!Number.isFinite(parsed) || parsed <= 0) return CAMPAIGN_COST_CAP_DEFAULT;
  return Math.min(CAMPAIGN_COST_CAP_MAX, Math.round(parsed * 100) / 100);
}

/** Zero-based phase index for the live progress stepper, or -1 for terminal statuses. */
export function campaignPhaseIndex(status: CampaignStatus): number {
  return (CAMPAIGN_PHASES as readonly string[]).indexOf(status);
}

export type CampaignStartErrorKey =
  "budgetExceeded" | "conflict" | "unpricedModel" | "invalid" | "failed";

export function campaignStartError(status: number): CampaignStartErrorKey {
  if (status === 402) return "budgetExceeded";
  if (status === 409) return "conflict";
  if (status === 503) return "unpricedModel";
  if (status === 422) return "invalid";
  return "failed";
}

export type CampaignCancelErrorKey = "conflict" | "failed";

export function campaignCancelError(status: number): CampaignCancelErrorKey {
  return status === 409 ? "conflict" : "failed";
}

export type CampaignDecisionErrorKey =
  | "budgetExceeded"
  | "maxRevisions"
  | "jobArchived"
  | "invalidStage"
  | "applicationNotFound"
  | "candidateNotEligible"
  | "candidateAlreadyApplied"
  | "conflict"
  | "invalid"
  | "unpricedModel"
  | "failed";

export function campaignDecisionError(
  status: number,
  code?: string | null,
): CampaignDecisionErrorKey {
  if (status === 402) return "budgetExceeded";
  if (status === 503) return "unpricedModel";
  if (status === 422) return "invalid";
  if (status === 409) {
    if (code === "MAX_REVISIONS_REACHED") return "maxRevisions";
    if (code === "JOB_ARCHIVED") return "jobArchived";
    if (code === "INVALID_STAGE_TRANSITION" || code === "STAGE_CONFLICT") return "invalidStage";
    if (code === "APPLICATION_NOT_FOUND") return "applicationNotFound";
    if (code === "CANDIDATE_NOT_ELIGIBLE") return "candidateNotEligible";
    if (code === "CANDIDATE_ALREADY_APPLIED") return "candidateAlreadyApplied";
    return "conflict";
  }
  return "failed";
}

/** Proposal IDs selectable by a Recruiter on APPROVE (SHORTLIST + REDISCOVERY). */
export function selectableProposalIds(proposals: readonly CampaignProposal[]): string[] {
  return proposals
    .filter((p) => p.kind === "SHORTLIST" || p.kind === "REDISCOVERY")
    .map((p) => p.id);
}

/** Immutably toggle one proposal ID in the Checkpoint selection set. */
export function toggleProposalId(selected: ReadonlySet<string>, id: string): Set<string> {
  const next = new Set(selected);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return next;
}

/** Whether a Campaign at Checkpoint still has REVISE budget remaining (FR-A0: max 3). */
export function canReviseCampaign(
  campaign: Pick<CampaignDetail, "status" | "revision_count">,
): boolean {
  return (
    campaign.status === "AWAITING_DECISION" && campaign.revision_count < CAMPAIGN_MAX_REVISE_ROUNDS
  );
}

/** Whether a REJECTED Campaign was auto-expired after 14 days without a Recruiter Decision. */
export function isExpiredCheckpoint(campaign: Pick<CampaignDetail, "status" | "events">): boolean {
  if (campaign.status !== "REJECTED") return false;
  const latestDecision = campaign.events.findLast((ev) => ev.type === "DECISION");
  return latestDecision?.payload?.reason === "CHECKPOINT_EXPIRED";
}

export function knownCampaignTool(name: unknown): CampaignToolName | null {
  if (typeof name !== "string") return null;
  return (CAMPAIGN_TOOLS as readonly string[]).includes(name) ? (name as CampaignToolName) : null;
}

export const CAMPAIGN_TOOL_STATUSES = ["SUCCEEDED", "SKIPPED", "FAILED", "CANCELLED"] as const;
export type CampaignToolStatus = (typeof CAMPAIGN_TOOL_STATUSES)[number];

export const CAMPAIGN_REFLECTION_DECISIONS = ["CHECKPOINT", "REPLAN", "ESCALATE"] as const;
export type CampaignReflectionDecision = (typeof CAMPAIGN_REFLECTION_DECISIONS)[number];

export const CAMPAIGN_ESCALATION_CODES = [
  "EMPTY_POOL",
  "MAX_REFLECT_ROUNDS",
  "INSUFFICIENT_QUALIFIED",
  "INSUFFICIENT_AFTER_RECOVERY",
] as const;
export type CampaignEscalationCode = (typeof CAMPAIGN_ESCALATION_CODES)[number];

export function knownCampaignErrorCode(code: string | null): CampaignErrorCode | null {
  if (!code) return null;
  return (CAMPAIGN_ERROR_CODES as readonly string[]).includes(code)
    ? (code as CampaignErrorCode)
    : null;
}

export function knownToolStatus(value: unknown): CampaignToolStatus | null {
  if (typeof value !== "string") return null;
  return (CAMPAIGN_TOOL_STATUSES as readonly string[]).includes(value)
    ? (value as CampaignToolStatus)
    : null;
}

export function knownReflectionDecision(value: unknown): CampaignReflectionDecision | null {
  if (typeof value !== "string") return null;
  return (CAMPAIGN_REFLECTION_DECISIONS as readonly string[]).includes(value)
    ? (value as CampaignReflectionDecision)
    : null;
}

export function knownEscalationCode(value: unknown): CampaignEscalationCode | null {
  if (typeof value !== "string") return null;
  return (CAMPAIGN_ESCALATION_CODES as readonly string[]).includes(value)
    ? (value as CampaignEscalationCode)
    : null;
}
