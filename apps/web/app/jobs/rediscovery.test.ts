import { createTranslator } from "next-intl";
import { expect, test } from "vitest";

import { CATALOGS } from "../../i18n/messages";
import {
  REDISCOVERY_TOP_K_DEFAULT,
  REDISCOVERY_TOP_K_MAX,
  REDISCOVERY_TOP_K_MIN,
  type RediscoveryCandidate,
  type RediscoveryScore,
  canRetryRediscoveryScore,
  clampTopK,
  formatSimilarity,
  isRediscoveryResultForJob,
  parseTopK,
  rediscoveryAddError,
  rediscoveryLoadError,
  rediscoveryRetryError,
  rediscoveryScoreError,
  toggleAllSelection,
  toggleSelection,
} from "./rediscovery";

const tEn = createTranslator({ locale: "en", messages: CATALOGS.en, namespace: "rediscovery" });
const tVi = createTranslator({ locale: "vi", messages: CATALOGS.vi, namespace: "rediscovery" });

const sampleCandidates: RediscoveryCandidate[] = [
  {
    candidate_id: "c-1",
    full_name: "Nguyễn Văn An",
    email: "an@example.com",
    cv_document_id: "cv-1",
    file_name: "an.pdf",
    last_activity_at: "2026-11-20T00:00:00Z",
    similarity: 0.9123,
    anomalies: [],
    score: null,
    stale_score: false,
  },
  {
    candidate_id: "c-2",
    full_name: "Trần Thị Bình",
    email: null,
    cv_document_id: "cv-2",
    file_name: "binh.docx",
    last_activity_at: "2026-11-18T00:00:00Z",
    similarity: 0.78,
    anomalies: [],
    score: null,
    stale_score: false,
  },
];

const baseScore: RediscoveryScore = {
  status: "FAILED",
  cv_document_id: "cv-1",
  model: "gpt-4o",
  embedding_model: "text-embedding-3-small",
  prompt_version: "v2",
  rubric_version: "v1",
  technical_score: null,
  soft_skills_score: null,
  experience_score: null,
  total_score: null,
  must_have_coverage: null,
  must_have_detail: null,
  experience_detail: null,
  rubric_grades: null,
  fit_gap_report: null,
  grounding_rate: null,
  error_code: "LLM_UNAVAILABLE",
  created_at: "2026-11-21T00:00:00Z",
  updated_at: "2026-11-21T00:00:00Z",
};

test("formats cosine similarity as locale-aware percentage and clamps out-of-range values", () => {
  expect(formatSimilarity(0.9123, "en")).toBe("91.2%");
  expect(formatSimilarity(0.9123, "vi")).toBe("91,2%");
  expect(formatSimilarity(-0.1, "en")).toBe("0%");
  expect(formatSimilarity(1.2, "en")).toBe("100%");
});

test("clamps and parses Top K input into [1, 50] with default 20", () => {
  expect(clampTopK(0)).toBe(REDISCOVERY_TOP_K_MIN);
  expect(clampTopK(99)).toBe(REDISCOVERY_TOP_K_MAX);
  expect(clampTopK(12.9)).toBe(12);
  expect(clampTopK(Number.NaN)).toBe(REDISCOVERY_TOP_K_DEFAULT);

  expect(parseTopK("")).toBe(20);
  expect(parseTopK("   ")).toBe(20);
  expect(parseTopK("15")).toBe(15);
  expect(parseTopK("0")).toBe(1);
  expect(parseTopK("100")).toBe(50);
});

test("maps load, add, score, and retry HTTP error statuses to localized catalog messages", () => {
  expect(rediscoveryLoadError(tEn, 402)).toBe(tEn("budgetExceeded"));
  expect(rediscoveryLoadError(tEn, 409)).toBe(tEn("confirmCriteriaFirst"));
  expect(rediscoveryLoadError(tEn, 503)).toBe(tEn("unavailable"));
  expect(rediscoveryLoadError(tEn, 500)).toBe(tEn("loadFailed"));

  expect(rediscoveryAddError(tVi, 404)).toBe(tVi("notEligible"));
  expect(rediscoveryAddError(tVi, 409)).toBe(tVi("conflict"));
  expect(rediscoveryAddError(tVi, 500)).toBe(tVi("addFailed"));

  expect(rediscoveryScoreError(tEn, 402)).toBe(tEn("budgetExceeded"));
  expect(rediscoveryScoreError(tEn, 409)).toBe(tEn("scoreConflict"));
  expect(rediscoveryScoreError(tEn, 503)).toBe(tEn("scoreUnavailable"));
  expect(rediscoveryScoreError(tEn, 500)).toBe(tEn("scoreStartFailed"));

  expect(rediscoveryRetryError(tVi, 402)).toBe(tVi("budgetExceeded"));
  expect(rediscoveryRetryError(tVi, 409)).toBe(tVi("retryConflict"));
  expect(rediscoveryRetryError(tVi, 503)).toBe(tVi("scoreUnavailable"));
  expect(rediscoveryRetryError(tVi, 500)).toBe(tVi("retryFailed"));
});

test("allows manual retry only for FAILED scores with LLM_UNAVAILABLE or STUCK", () => {
  expect(canRetryRediscoveryScore(null)).toBe(false);
  expect(canRetryRediscoveryScore({ ...baseScore, status: "PENDING", error_code: null })).toBe(
    false,
  );
  expect(canRetryRediscoveryScore({ ...baseScore, status: "SCORED", error_code: null })).toBe(
    false,
  );
  expect(canRetryRediscoveryScore({ ...baseScore, error_code: "LLM_UNAVAILABLE" })).toBe(true);
  expect(canRetryRediscoveryScore({ ...baseScore, error_code: "STUCK" })).toBe(true);
  expect(canRetryRediscoveryScore({ ...baseScore, error_code: "SCORING_FAILED" })).toBe(false);
  expect(canRetryRediscoveryScore({ ...baseScore, error_code: "READ_FAILED" })).toBe(false);
});

test("matches rediscovery.result SSE payloads to their Job id", () => {
  expect(isRediscoveryResultForJob({ job_id: "job-1", candidate_id: "c-1" }, "job-1")).toBe(true);
  expect(isRediscoveryResultForJob({ job_id: "job-2", candidate_id: "c-1" }, "job-1")).toBe(false);
  expect(isRediscoveryResultForJob(null, "job-1")).toBe(false);
  expect(isRediscoveryResultForJob("job-1", "job-1")).toBe(false);
});

test("toggles single and select-all candidate selections cleanly", () => {
  const one = toggleSelection(new Set(), "c-1");
  expect([...one]).toEqual(["c-1"]);
  expect([...toggleSelection(one, "c-1")]).toEqual([]);

  const all = toggleAllSelection(one, sampleCandidates);
  expect([...all].sort()).toEqual(["c-1", "c-2"]);
  expect([...toggleAllSelection(all, sampleCandidates)]).toEqual([]);
});
