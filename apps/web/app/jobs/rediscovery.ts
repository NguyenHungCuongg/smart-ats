// Talent Rediscovery types and pure helpers (FR-A1.6, NFR-USE-03).

import type { Translator } from "../../i18n/messages";

export type RediscoveryCandidate = {
  candidate_id: string;
  full_name: string | null;
  email: string | null;
  cv_document_id: string;
  file_name: string;
  last_activity_at: string;
  similarity: number;
};

export type RediscoveryResponse = {
  embedding_model: string;
  candidates: RediscoveryCandidate[];
};

const LOAD_ERRORS: Record<number, "budgetExceeded" | "confirmCriteriaFirst" | "unavailable"> = {
  402: "budgetExceeded",
  409: "confirmCriteriaFirst",
  503: "unavailable",
};

const ADD_ERRORS: Record<number, "notEligible" | "conflict"> = {
  404: "notEligible",
  409: "conflict",
};

/** Format cosine similarity in [0, 1] as a locale-aware percentage (e.g. "85.4%" / "85,4%"). */
export function formatSimilarity(similarity: number, locale: string): string {
  const clamped = Math.max(0, Math.min(1, similarity));
  return new Intl.NumberFormat(locale, {
    style: "percent",
    maximumFractionDigits: 1,
  }).format(clamped);
}

export function rediscoveryLoadError(t: Translator<"rediscovery">, status: number): string {
  return t(LOAD_ERRORS[status] ?? "loadFailed");
}

export function rediscoveryAddError(t: Translator<"rediscovery">, status: number): string {
  return t(ADD_ERRORS[status] ?? "addFailed");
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
