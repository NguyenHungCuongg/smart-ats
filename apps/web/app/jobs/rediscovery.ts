// Talent Rediscovery types and pure helpers (FR-A1.6, FR-A1.3, NFR-USE-03).

import type { Translator } from "../../i18n/messages";
import type { ScoreDetails } from "./scoring";

export type RediscoveryScore = ScoreDetails & {
  status: "PENDING" | "SCORED" | "FAILED";
  cv_document_id: string;
  model: string;
  embedding_model: string;
  prompt_version: string;
  rubric_version: string;
  grounding_rate: number | null;
  error_code: string | null;
  created_at: string;
  updated_at: string;
};

export type RediscoveryCandidate = {
  candidate_id: string;
  full_name: string | null;
  email: string | null;
  cv_document_id: string;
  file_name: string;
  last_activity_at: string;
  similarity: number;
  anomalies: string[];
  score: RediscoveryScore | null;
  stale_score: boolean;
};

export type RediscoveryResponse = {
  embedding_model: string;
  scoring_running: boolean;
  candidates: RediscoveryCandidate[];
};

export const REDISCOVERY_TOP_K_MIN = 1;
export const REDISCOVERY_TOP_K_MAX = 50;
export const REDISCOVERY_TOP_K_DEFAULT = 20;

const LOAD_ERRORS: Record<number, "budgetExceeded" | "confirmCriteriaFirst" | "unavailable"> = {
  402: "budgetExceeded",
  409: "confirmCriteriaFirst",
  503: "unavailable",
};

const ADD_ERRORS: Record<number, "notEligible" | "conflict"> = {
  404: "notEligible",
  409: "conflict",
};

const SCORE_ERRORS: Record<number, "budgetExceeded" | "scoreConflict" | "scoreUnavailable"> = {
  402: "budgetExceeded",
  409: "scoreConflict",
  503: "scoreUnavailable",
};

const RETRY_ERRORS: Record<number, "budgetExceeded" | "retryConflict" | "scoreUnavailable"> = {
  402: "budgetExceeded",
  409: "retryConflict",
  503: "scoreUnavailable",
};

/** Format cosine similarity in [0, 1] as a locale-aware percentage (e.g. "85.4%" / "85,4%"). */
export function formatSimilarity(similarity: number, locale: string): string {
  const clamped = Math.max(0, Math.min(1, similarity));
  return new Intl.NumberFormat(locale, {
    style: "percent",
    maximumFractionDigits: 1,
  }).format(clamped);
}

/** Clamp Top K to an integer in [1, 50], defaulting to 20 when invalid. */
export function clampTopK(value: number): number {
  if (!Number.isFinite(value)) return REDISCOVERY_TOP_K_DEFAULT;
  return Math.min(REDISCOVERY_TOP_K_MAX, Math.max(REDISCOVERY_TOP_K_MIN, Math.trunc(value)));
}

/** Parse a Top K text input, falling back to 20 when blank or invalid. */
export function parseTopK(raw: string): number {
  if (raw.trim() === "") return REDISCOVERY_TOP_K_DEFAULT;
  return clampTopK(Number(raw));
}

/** Whether a failed Rediscovery score can be manually retried (LLM_UNAVAILABLE or STUCK). */
export function canRetryRediscoveryScore(score: RediscoveryScore | null): boolean {
  return (
    score !== null &&
    score.status === "FAILED" &&
    (score.error_code === "LLM_UNAVAILABLE" || score.error_code === "STUCK")
  );
}

/** True when a `rediscovery.result` SSE payload belongs to the given Job. */
export function isRediscoveryResultForJob(data: unknown, jobId: string): boolean {
  return (
    typeof data === "object" &&
    data !== null &&
    "job_id" in data &&
    (data as { job_id: unknown }).job_id === jobId
  );
}

function mapStatusError(
  t: Translator<"rediscovery">,
  table: Record<number, string>,
  fallback: string,
  status: number,
): string {
  return t((table[status] ?? fallback) as Parameters<Translator<"rediscovery">>[0]);
}

export function rediscoveryLoadError(t: Translator<"rediscovery">, status: number): string {
  return mapStatusError(t, LOAD_ERRORS, "loadFailed", status);
}

export function rediscoveryAddError(t: Translator<"rediscovery">, status: number): string {
  return mapStatusError(t, ADD_ERRORS, "addFailed", status);
}

export function rediscoveryScoreError(t: Translator<"rediscovery">, status: number): string {
  return mapStatusError(t, SCORE_ERRORS, "scoreStartFailed", status);
}

export function rediscoveryRetryError(t: Translator<"rediscovery">, status: number): string {
  return mapStatusError(t, RETRY_ERRORS, "retryFailed", status);
}

export function toggleSelection(selected: ReadonlySet<string>, candidateId: string): Set<string> {
  const next = new Set(selected);
  if (next.has(candidateId)) next.delete(candidateId);
  else next.add(candidateId);
  return next;
}

export function toggleAllSelection(
  selected: ReadonlySet<string>,
  candidates: readonly RediscoveryCandidate[],
): Set<string> {
  if (candidates.length === 0) return new Set();
  const allSelected = candidates.every((c) => selected.has(c.candidate_id));
  if (allSelected) return new Set();
  return new Set(candidates.map((c) => c.candidate_id));
}
