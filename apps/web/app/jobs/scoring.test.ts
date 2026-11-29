import { createTranslator } from "next-intl";
import { expect, test } from "vitest";

import type { Locale } from "../../i18n/locale";
import { CATALOGS } from "../../i18n/messages";
import {
  DEFAULT_RESULT_FILTER,
  MAX_INTERVIEW_QUESTION_APPLICATIONS,
  type ScoreResult,
  buildInterviewQuestionsPayload,
  buildShortlistPayload,
  canConfirmShortlist,
  canRetryInterviewQuestions,
  canShortlist,
  clampTopN,
  filterResults,
  interviewQuestionsError,
  interviewQuestionsSelectionError,
  newestOnly,
  parseTopN,
  scoreBlocker,
  shortlistError,
  suggestTopN,
} from "./scoring";

const t = (locale: Locale) =>
  createTranslator({ locale, messages: CATALOGS[locale], namespace: "scoring" });

const confirmed = { criteria_confirmed_at: "2026-10-16T08:00:00Z" };

function makeResult(overrides: Partial<ScoreResult> = {}): ScoreResult {
  return {
    application_id: "app-1",
    full_name: "Nguyễn Văn An",
    stage: "APPLIED",
    version: 0,
    status: "SCORED",
    cv_document_id: "cv-1",
    current_cv_document_id: "cv-1",
    technical_score: 80,
    soft_skills_score: 70,
    experience_score: 75,
    total_score: 76.5,
    must_have_coverage: 0.8,
    must_have_detail: null,
    experience_detail: null,
    rubric_grades: null,
    fit_gap_report: null,
    anomalies: [],
    error_code: null,
    interview_questions: null,
    ...overrides,
  };
}

test("a confirmed Job with Applications and no running run can be scored", () => {
  expect(scoreBlocker(t("vi"), confirmed, 2, null)).toBeNull();
  expect(scoreBlocker(t("vi"), confirmed, 2, { running: false })).toBeNull();
});

test("scoring waits for confirmed criteria, an Application and the running run", () => {
  expect(scoreBlocker(t("vi"), { criteria_confirmed_at: null }, 2, null)).toBe(
    "Xác nhận criteria trước khi chấm điểm.",
  );
  expect(scoreBlocker(t("vi"), confirmed, 0, null)).toBe("Job chưa có Application nào.");
  expect(scoreBlocker(t("vi"), confirmed, 2, { running: true })).toBe("Đang chấm điểm…");
  expect(scoreBlocker(t("en"), { criteria_confirmed_at: null }, 2, null)).toBe(
    "Confirm the criteria before scoring.",
  );
  expect(scoreBlocker(t("en"), confirmed, 0, null)).toBe("The Job has no Applications yet.");
  expect(scoreBlocker(t("en"), confirmed, 2, { running: true })).toBe("Scoring…");
});

test("a load that finishes after a newer one is dropped", async () => {
  const shown: string[] = [];
  const load = newestOnly<string>((value) => shown.push(value));
  let finishOld!: (value: string) => void;

  const old = load(new Promise((resolve) => (finishOld = resolve)));
  await load(Promise.resolve("new run"));
  finishOld("old run");
  await old;

  expect(shown).toEqual(["new run"]);
});

test("filterResults applies min Total, per-axis scores, Must-have Coverage %, and anomaly filters", () => {
  const results: ScoreResult[] = [
    makeResult({
      application_id: "top",
      total_score: 88,
      technical_score: 90,
      soft_skills_score: 80,
      experience_score: 85,
      must_have_coverage: 1.0,
      anomalies: [],
    }),
    makeResult({
      application_id: "mid-anomaly",
      total_score: 75,
      technical_score: 82,
      soft_skills_score: 60,
      experience_score: 70,
      must_have_coverage: 2 / 3,
      anomalies: ["Khoảng trống 12 tháng"],
    }),
    makeResult({
      application_id: "low-coverage",
      total_score: 65,
      technical_score: 60,
      soft_skills_score: 85,
      experience_score: 60,
      must_have_coverage: 0.29,
      anomalies: [],
    }),
    makeResult({
      application_id: "pending",
      status: "PENDING",
      total_score: null,
      technical_score: null,
      soft_skills_score: null,
      experience_score: null,
      must_have_coverage: null,
      anomalies: ["Mốc thời gian chồng chéo"],
    }),
  ];

  // Default filter preserves all results including PENDING.
  expect(filterResults(results, DEFAULT_RESULT_FILTER).map((r) => r.application_id)).toEqual([
    "top",
    "mid-anomaly",
    "low-coverage",
    "pending",
  ]);

  // Min Total excludes unscored rows and rows below threshold.
  expect(
    filterResults(results, { ...DEFAULT_RESULT_FILTER, minTotal: "75" }).map(
      (r) => r.application_id,
    ),
  ).toEqual(["top", "mid-anomaly"]);

  // Per-axis thresholds combine with AND semantics.
  expect(
    filterResults(results, {
      ...DEFAULT_RESULT_FILTER,
      minTechnical: "80",
      minSoftSkills: "70",
      minExperience: "80",
    }).map((r) => r.application_id),
  ).toEqual(["top"]);

  // Coverage uses 0–100% scale cleanly across floating-point boundaries.
  expect(
    filterResults(results, { ...DEFAULT_RESULT_FILTER, minCoverage: "29" }).map(
      (r) => r.application_id,
    ),
  ).toEqual(["top", "mid-anomaly", "low-coverage"]);
  expect(
    filterResults(results, { ...DEFAULT_RESULT_FILTER, minCoverage: "67" }).map(
      (r) => r.application_id,
    ),
  ).toEqual(["top"]);

  // Anomaly filter: none vs with.
  expect(
    filterResults(results, { ...DEFAULT_RESULT_FILTER, anomalies: "none" }).map(
      (r) => r.application_id,
    ),
  ).toEqual(["top", "low-coverage"]);
  expect(
    filterResults(results, { ...DEFAULT_RESULT_FILTER, anomalies: "with" }).map(
      (r) => r.application_id,
    ),
  ).toEqual(["mid-anomaly", "pending"]);
});

test("suggestTopN picks up to N SCORED results in active non-SHORTLISTED stages and clamps 1..50", () => {
  const results: ScoreResult[] = [
    makeResult({ application_id: "already-shortlisted", stage: "SHORTLISTED" }),
    makeResult({ application_id: "applied-1", stage: "APPLIED" }),
    makeResult({ application_id: "hired", stage: "HIRED" }),
    makeResult({ application_id: "screening-2", stage: "SCREENING" }),
    makeResult({ application_id: "rejected", stage: "REJECTED" }),
    makeResult({ application_id: "interview-3", stage: "INTERVIEW" }),
    makeResult({ application_id: "offer-4", stage: "OFFER" }),
    makeResult({ application_id: "applied-5", stage: "APPLIED" }),
    makeResult({ application_id: "applied-6", stage: "APPLIED" }),
    makeResult({
      application_id: "pending",
      status: "PENDING",
      stage: "APPLIED",
      total_score: null,
    }),
    makeResult({ application_id: "failed", status: "FAILED", stage: "APPLIED", total_score: null }),
  ];

  expect(canShortlist(results[0])).toBe(false);
  expect(canShortlist(results[1])).toBe(true);
  expect(canShortlist(results[2])).toBe(false);
  expect(canShortlist(results[4])).toBe(false);
  expect(canShortlist(results[9])).toBe(false);

  // Default Top 5 skips SHORTLISTED, HIRED, REJECTED, PENDING, FAILED.
  expect(suggestTopN(results)).toEqual([
    "applied-1",
    "screening-2",
    "interview-3",
    "offer-4",
    "applied-5",
  ]);
  expect(suggestTopN(results, 2)).toEqual(["applied-1", "screening-2"]);

  // Clamp boundaries 1..50 and non-finite/blank fallback to 5.
  expect(clampTopN(0)).toBe(1);
  expect(clampTopN(-4)).toBe(1);
  expect(clampTopN(51)).toBe(50);
  expect(clampTopN(3.9)).toBe(3);
  expect(clampTopN(Number.NaN)).toBe(5);
  expect(parseTopN("")).toBe(5);
  expect(parseTopN("   ")).toBe(5);
  expect(parseTopN("0")).toBe(1);
  expect(parseTopN("60")).toBe(50);
  expect(parseTopN("7")).toBe(7);
  expect(suggestTopN(results, 0)).toEqual(["applied-1"]);
});

test("buildShortlistPayload and canConfirmShortlist enforce shortlist eligibility and shortlistError localizes status", () => {
  const results: ScoreResult[] = [
    makeResult({ application_id: "a1", version: 2, stage: "APPLIED" }),
    makeResult({ application_id: "a2", version: 5, stage: "SCREENING" }),
    makeResult({ application_id: "a3", status: "PENDING", version: 0, total_score: null }),
    makeResult({ application_id: "a4", version: 1, stage: "SHORTLISTED" }),
    makeResult({ application_id: "a5", version: 3, stage: "HIRED" }),
    makeResult({ application_id: "a6", version: 4, stage: "REJECTED" }),
  ];

  expect(canConfirmShortlist(results, new Set())).toBe(false);
  expect(canConfirmShortlist(results, new Set(["a1", "a2"]))).toBe(true);
  expect(canConfirmShortlist(results, new Set(["a4"]))).toBe(false);
  expect(canConfirmShortlist(results, new Set(["a1", "a4"]))).toBe(false);
  expect(canConfirmShortlist(results, new Set(["a1", "a5"]))).toBe(false);
  expect(canConfirmShortlist(results, new Set(["a1", "a6"]))).toBe(false);

  expect(buildShortlistPayload(results, new Set(["a2", "a1", "a3", "a4"]))).toEqual({
    applications: [
      { id: "a1", version: 2 },
      { id: "a2", version: 5 },
    ],
    to_stage: "SHORTLISTED",
  });

  expect(shortlistError(t("vi"), 409)).toBe(CATALOGS.vi.scoring.shortlistConflict);
  expect(shortlistError(t("en"), 409)).toBe(CATALOGS.en.scoring.shortlistConflict);
  expect(shortlistError(t("vi"), 422)).toBe(CATALOGS.vi.scoring.shortlistReopenRequired);
  expect(shortlistError(t("en"), 500)).toBe(CATALOGS.en.scoring.shortlistFailed);
});

test("interview question batch selection enforces 20-candidate limit, pending guard, and retry rules", () => {
  const twentyOne = Array.from({ length: 21 }, (_, i) =>
    makeResult({ application_id: `app-${i + 1}` }),
  );
  const twentyIds = new Set(twentyOne.slice(0, 20).map((r) => r.application_id));
  const twentyOneIds = new Set(twentyOne.map((r) => r.application_id));

  expect(MAX_INTERVIEW_QUESTION_APPLICATIONS).toBe(20);
  expect(buildInterviewQuestionsPayload(twentyOne, twentyIds)).toHaveLength(20);
  expect(interviewQuestionsSelectionError(t("vi"), twentyOne, twentyIds)).toBeNull();
  expect(interviewQuestionsSelectionError(t("vi"), twentyOne, twentyOneIds)).toBe(
    "Chỉ chọn tối đa 20 ứng viên mỗi lượt sinh câu hỏi phỏng vấn.",
  );
  expect(interviewQuestionsSelectionError(t("en"), twentyOne, twentyOneIds)).toBe(
    "Select at most 20 candidates per interview question request.",
  );

  const withPending = [
    makeResult({
      application_id: "pending-q",
      interview_questions: {
        status: "PENDING",
        model: "gpt-4.1-mini",
        prompt_version: "v1",
        created_at: "2026-11-29T08:00:00Z",
        error_code: null,
        questions: null,
      },
    }),
  ];
  expect(interviewQuestionsSelectionError(t("vi"), withPending, new Set(["pending-q"]))).toBe(
    CATALOGS.vi.scoring.questionsAlreadyPending,
  );

  expect(canRetryInterviewQuestions(null)).toBe(false);
  expect(
    canRetryInterviewQuestions({
      status: "FAILED",
      model: "m",
      prompt_version: "v1",
      created_at: "2026-11-29T08:00:00Z",
      error_code: "LLM_UNAVAILABLE",
      questions: null,
    }),
  ).toBe(true);
  expect(
    canRetryInterviewQuestions({
      status: "FAILED",
      model: "m",
      prompt_version: "v1",
      created_at: "2026-11-29T08:00:00Z",
      error_code: "STUCK",
      questions: null,
    }),
  ).toBe(true);
  expect(
    canRetryInterviewQuestions({
      status: "FAILED",
      model: "m",
      prompt_version: "v1",
      created_at: "2026-11-29T08:00:00Z",
      error_code: "QUESTION_GEN_FAILED",
      questions: null,
    }),
  ).toBe(false);

  expect(interviewQuestionsError(t("vi"), 402)).toBe(CATALOGS.vi.scoring.budgetExceeded);
  expect(interviewQuestionsError(t("en"), 409)).toBe(CATALOGS.en.scoring.questionsConflict);
  expect(interviewQuestionsError(t("en"), 422)).toBe(
    "Select at most 20 candidates per interview question request.",
  );
  expect(interviewQuestionsError(t("en"), 503)).toBe(CATALOGS.en.scoring.unpricedModel);
  expect(interviewQuestionsError(t("en"), 500)).toBe(CATALOGS.en.scoring.questionsStartFailed);
});
