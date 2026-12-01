// A Job's latest Scoring Run as the API sends it, ranking filters and Shortlist selection
// (FR-A1.3, FR-A1.4).

import type { Translator } from "../../i18n/messages";
import type { Job, Weights } from "./criteria";
import { type Stage, ask, targets } from "./pipeline";

/** One Fit-Gap Report item or rubric reason; `grounded` is false when no Evidence is left. */
export type Claim = { text?: string; reason?: string; evidence: string[]; grounded: boolean };
export type Axis = "technical" | "soft_skills" | "experience";

/** How a must-have matched a CV skill, from Scoring v1 on. */
export type Match = {
  must_have: string;
  cv_skill: string;
  method: "EXACT" | "ALIAS" | "SEMANTIC";
  /** The cosine of the two names, for a SEMANTIC match. */
  similarity: number | null;
};

/** A work history entry; `months` is null when its dates could not be counted. */
export type TimelineEntry = {
  company: string | null;
  title: string | null;
  start: string | null;
  end: string | null;
  months: number | null;
};

export type InterviewQuestionTargetType = "GAP" | "SOFT_SKILL_CLAIM";

/** One 4-part STAR interview question anchored to a Gap or Soft-Skill Claim (FR-A1.4). */
export type InterviewQuestion = {
  target_type: InterviewQuestionTargetType;
  target_text: string;
  question: string;
  purpose: string;
  follow_up: string;
  good_answer_signals: string;
};

/** Outbox status and generated STAR interview questions attached to one Score Result. */
export type InterviewQuestionSet = {
  status: "PENDING" | "SUCCEEDED" | "FAILED";
  model: string;
  prompt_version: string;
  created_at: string;
  error_code: string | null;
  questions: InterviewQuestion[] | null;
};

/** Shared 3-axis scoring outputs carried by both ScoreResult and RediscoveryScore (FR-A1.3, FR-A1.6). */
export type ScoreDetails = {
  technical_score: number | null;
  soft_skills_score: number | null;
  experience_score: number | null;
  total_score: number | null;
  /** 0–1. */
  must_have_coverage: number | null;
  /** `matches` is absent from a v0 Score Result. */
  must_have_detail: { matched: string[]; missing: string[]; matches?: Match[] } | null;
  /** The Experience timeline, computed from the CV; null before v1. */
  experience_detail: {
    entries: TimelineEntry[];
    /** A month several entries share counts once. */
    total_months: number;
    unreadable: TimelineEntry[];
  } | null;
  rubric_grades: Record<Axis, Claim & { grade: number }> | null;
  fit_gap_report: Record<"strengths" | "gaps" | "recommendations", Claim[]> | null;
};

export type ScoreResult = ScoreDetails & {
  application_id: string;
  full_name: string | null;
  stage: Stage;
  version: number;
  status: "PENDING" | "SCORED" | "FAILED";
  /** The CV scored, and the Application's CV now. */
  cv_document_id: string;
  current_cv_document_id: string;
  anomalies: string[];
  error_code: string | null;
  interview_questions: InterviewQuestionSet | null;
};

export type ScoringRun = {
  id: string;
  status: "RUNNING" | "COMPLETED" | "PARTIAL";
  /** Whether it still blocks a new run; the API owns that rule. */
  running: boolean;
  weights: Weights;
  model: string;
  created_at: string;
  completed_at: string | null;
  results: ScoreResult[];
};

export type AnomalyFilter = "all" | "none" | "with";

export type ResultFilter = {
  minTotal: string;
  minTechnical: string;
  minSoftSkills: string;
  minExperience: string;
  /** 0–100 (%). */
  minCoverage: string;
  anomalies: AnomalyFilter;
};

export const DEFAULT_RESULT_FILTER: ResultFilter = {
  minTotal: "",
  minTechnical: "",
  minSoftSkills: "",
  minExperience: "",
  minCoverage: "",
  anomalies: "all",
};

export const TOP_N_MIN = 1;
export const TOP_N_MAX = 50;
export const TOP_N_DEFAULT = 5;
export const MAX_INTERVIEW_QUESTION_APPLICATIONS = 20;

function parseMin(raw: string): number | null {
  if (raw.trim() === "") return null;
  const parsed = Number(raw);
  return Number.isFinite(parsed) ? parsed : null;
}

/** True when any filter criterion differs from the default unfiltered view. */
export function hasActiveFilter(filter: ResultFilter): boolean {
  return (
    filter.minTotal.trim() !== "" ||
    filter.minTechnical.trim() !== "" ||
    filter.minSoftSkills.trim() !== "" ||
    filter.minExperience.trim() !== "" ||
    filter.minCoverage.trim() !== "" ||
    filter.anomalies !== "all"
  );
}

/** Filter ranked Score Results by min Total/axis scores, min Must-have Coverage (%) and anomalies. */
export function filterResults(results: ScoreResult[], filter: ResultFilter): ScoreResult[] {
  const minTotal = parseMin(filter.minTotal);
  const minTechnical = parseMin(filter.minTechnical);
  const minSoftSkills = parseMin(filter.minSoftSkills);
  const minExperience = parseMin(filter.minExperience);
  const minCoverage = parseMin(filter.minCoverage);

  return results.filter((result) => {
    if (minTotal !== null && (result.total_score === null || result.total_score < minTotal)) {
      return false;
    }
    if (
      minTechnical !== null &&
      (result.technical_score === null || result.technical_score < minTechnical)
    ) {
      return false;
    }
    if (
      minSoftSkills !== null &&
      (result.soft_skills_score === null || result.soft_skills_score < minSoftSkills)
    ) {
      return false;
    }
    if (
      minExperience !== null &&
      (result.experience_score === null || result.experience_score < minExperience)
    ) {
      return false;
    }
    if (
      minCoverage !== null &&
      (result.must_have_coverage === null || result.must_have_coverage * 100 + 1e-9 < minCoverage)
    ) {
      return false;
    }
    if (filter.anomalies === "none" && result.anomalies.length > 0) return false;
    if (filter.anomalies === "with" && result.anomalies.length === 0) return false;
    return true;
  });
}

/** Clamp the Top N input to an integer in [1, 50], defaulting to 5 when invalid. */
export function clampTopN(value: number): number {
  if (!Number.isFinite(value)) return TOP_N_DEFAULT;
  return Math.min(TOP_N_MAX, Math.max(TOP_N_MIN, Math.trunc(value)));
}

/** Parse a Top N text input, falling back to 5 when blank or invalid. */
export function parseTopN(raw: string): number {
  if (raw.trim() === "") return TOP_N_DEFAULT;
  return clampTopN(Number(raw));
}

/** Whether a Score Result is SCORED and can move directly to SHORTLISTED in bulk. */
export function canShortlist(result: Pick<ScoreResult, "status" | "stage">): boolean {
  return (
    result.status === "SCORED" &&
    targets(result.stage).includes("SHORTLISTED") &&
    ask(result.stage, "SHORTLISTED") !== "reopen"
  );
}

/** Pick up to N SCORED Applications from the filtered ranking eligible to move to SHORTLISTED. */
export function suggestTopN(results: ScoreResult[], limit: number = TOP_N_DEFAULT): string[] {
  const count = clampTopN(limit);
  return results
    .filter(canShortlist)
    .slice(0, count)
    .map((result) => result.application_id);
}

function selectedScored(results: ScoreResult[], selectedIds: ReadonlySet<string>): ScoreResult[] {
  return results.filter((r) => r.status === "SCORED" && selectedIds.has(r.application_id));
}

/** True when at least one SCORED result is selected and every selected one can move to SHORTLISTED. */
export function canConfirmShortlist(
  results: ScoreResult[],
  selectedIds: ReadonlySet<string>,
): boolean {
  const chosen = selectedScored(results, selectedIds);
  return chosen.length > 0 && chosen.every(canShortlist);
}

/** Payload for POST /api/jobs/{job_id}/applications/stage to Shortlist eligible selected results. */
export function buildShortlistPayload(
  results: ScoreResult[],
  selectedIds: ReadonlySet<string>,
): { applications: { id: string; version: number }[]; to_stage: "SHORTLISTED" } {
  return {
    applications: selectedScored(results, selectedIds)
      .filter(canShortlist)
      .map((r) => ({
        id: r.application_id,
        version: r.version,
      })),
    to_stage: "SHORTLISTED",
  };
}

/** Localized error message when confirming a Shortlist fails. */
export function shortlistError(t: Translator<"scoring">, status: number): string {
  if (status === 409) return t("shortlistConflict");
  if (status === 422) return t("shortlistReopenRequired");
  return t("shortlistFailed");
}

/** Ordered SCORED application_ids selected for interview-question generation. */
export function buildInterviewQuestionsPayload(
  results: ScoreResult[],
  selectedIds: ReadonlySet<string>,
): string[] {
  return selectedScored(results, selectedIds).map((r) => r.application_id);
}

/** Validation blocker for an interview-question generation request, or null when valid. */
export function interviewQuestionsSelectionError(
  t: Translator<"scoring">,
  results: ScoreResult[],
  selectedIds: ReadonlySet<string>,
): string | null {
  const chosen = selectedScored(results, selectedIds);
  if (chosen.length > MAX_INTERVIEW_QUESTION_APPLICATIONS) {
    return t("questionsLimitExceeded", { max: MAX_INTERVIEW_QUESTION_APPLICATIONS });
  }
  if (chosen.some((r) => r.interview_questions?.status === "PENDING")) {
    return t("questionsAlreadyPending");
  }
  return null;
}

/** Whether a failed interview question set can be manually retried (LLM_UNAVAILABLE or STUCK). */
export function canRetryInterviewQuestions(iq: InterviewQuestionSet | null): boolean {
  return (
    iq !== null &&
    iq.status === "FAILED" &&
    (iq.error_code === "LLM_UNAVAILABLE" || iq.error_code === "STUCK")
  );
}

/** Localized error message when requesting interview questions fails. */
export function interviewQuestionsError(t: Translator<"scoring">, status: number): string {
  if (status === 402) return t("budgetExceeded");
  if (status === 409) return t("questionsConflict");
  if (status === 422) {
    return t("questionsLimitExceeded", { max: MAX_INTERVIEW_QUESTION_APPLICATIONS });
  }
  if (status === 503) return t("unpricedModel");
  return t("questionsStartFailed");
}

/** Why the Job cannot be scored now, or null when it can. */
export function scoreBlocker(
  t: Translator<"scoring">,
  job: Pick<Job, "criteria_confirmed_at">,
  applications: number,
  run: Pick<ScoringRun, "running"> | null,
): string | null {
  if (!job.criteria_confirmed_at) return t("notConfirmed");
  if (applications === 0) return t("noApplications");
  if (run?.running) return t("running");
  return null;
}

/**
 * Wraps deliver so that, of loads started one after another, only the newest is delivered:
 * one that finishes after a newer one started is dropped.
 */
export function newestOnly<T>(deliver: (value: T) => void): (load: Promise<T>) => Promise<void> {
  let started = 0;
  return async (load) => {
    const mine = ++started;
    const value = await load;
    if (mine === started) deliver(value);
  };
}
