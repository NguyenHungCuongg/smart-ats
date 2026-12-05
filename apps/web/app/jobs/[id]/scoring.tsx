"use client";

import { useLocale, useTranslations } from "next-intl";
import { type ReactNode, useEffect, useState } from "react";

import { apiFetch } from "../../auth";
import { Badge } from "../../badge";
import { useProgressEvents } from "../../events";
import type { Job } from "../criteria";
import {
  type AnomalyFilter,
  type Claim,
  DEFAULT_RESULT_FILTER,
  type InterviewQuestionSet,
  type ResultFilter,
  type ScoreDetails,
  type ScoreResult,
  type ScoringRun,
  TOP_N_DEFAULT,
  TOP_N_MAX,
  TOP_N_MIN,
  type TimelineEntry,
  buildInterviewQuestionsPayload,
  buildShortlistPayload,
  canConfirmShortlist,
  canRetryInterviewQuestions,
  filterResults,
  hasActiveFilter,
  interviewQuestionsError,
  interviewQuestionsSelectionError,
  newestOnly,
  parseTopN,
  scoreBlocker,
  shortlistError,
  suggestTopN,
} from "../scoring";

const START_ERRORS: Record<number, "budgetExceeded" | "notEligible" | "unpricedModel"> = {
  402: "budgetExceeded",
  409: "notEligible",
  503: "unpricedModel",
};

// The result errors the catalog words (scoring.resultError); any other reads as a failure.
export const RESULT_ERRORS = [
  "NO_TEXT",
  "ENCRYPTED_PDF",
  "DOCX_TOO_LARGE",
  "UNREADABLE",
  "UNSUPPORTED_FORMAT",
  "READ_FAILED",
  "SCORING_FAILED",
  "STUCK",
  "LLM_UNAVAILABLE",
] as const;

const QUESTIONS_ERRORS = ["QUESTION_GEN_FAILED", "LLM_UNAVAILABLE", "STUCK"] as const;

type ShortlistStatus =
  { kind: "success"; count: number } | { kind: "emptyTopN" } | { kind: "error"; status: number };

type QuestionsStatus = { kind: "queued"; count: number } | { kind: "error"; status: number };

const SCORE_FILTER_FIELDS = [
  ["minTotal", "filterMinTotal"],
  ["minTechnical", "filterMinTechnical"],
  ["minSoftSkills", "filterMinSoftSkills"],
  ["minExperience", "filterMinExperience"],
  ["minCoverage", "filterMinCoverage"],
] as const;

/** Start a Scoring Run of the Job, filter its ranked results, and confirm a Shortlist (FR-A1.3, FR-A1.4). */
export function Scoring({
  job,
  editable,
  applications,
  syncVersion = 0,
  onActivity,
  onStageChanged,
  initialRun = null,
}: {
  job: Job;
  /** Whether a run may start or candidates may be shortlisted: not for a Reviewer, nor on an archived Job. */
  editable: boolean;
  applications: number;
  /** Bumped by sibling sections (e.g. Kanban Board moves) to refresh Stages and versions. */
  syncVersion?: number;
  /** Told whenever starting or retrying scoring should refresh Activity Timelines on the page. */
  onActivity?: () => void;
  /** Told whenever confirming a Shortlist should refresh Kanban Board and Activity Timelines. */
  onStageChanged?: () => void;
  /** Initial Scoring Run for tests; runtime loads the latest run from the API. */
  initialRun?: ScoringRun | null;
}) {
  const t = useTranslations("scoring");
  const locale = useLocale();
  const [run, setRun] = useState<ScoringRun | null>(initialRun);
  // The run shown: set by a start before its first load, so its events are not dropped.
  const [runId, setRunId] = useState<string | null>(initialRun?.id ?? null);
  const [retryingAppId, setRetryingAppId] = useState<string | null>(null);
  const [retryError, setRetryError] = useState<number | null>(null);
  const [filter, setFilter] = useState<ResultFilter>(DEFAULT_RESULT_FILTER);
  const [topNInput, setTopNInput] = useState(String(TOP_N_DEFAULT));
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [shortlisting, setShortlisting] = useState(false);
  const [shortlistStatus, setShortlistStatus] = useState<ShortlistStatus | null>(null);
  const [generatingQuestions, setGeneratingQuestions] = useState(false);
  const [generatingAppId, setGeneratingAppId] = useState<string | null>(null);
  const [retryingQuestionsAppId, setRetryingQuestionsAppId] = useState<string | null>(null);
  const [questionsStatus, setQuestionsStatus] = useState<QuestionsStatus | null>(null);
  const [questionsRetryError, setQuestionsRetryError] = useState<number | null>(null);
  // Bumped to reload the run.
  const [version, setVersion] = useState(0);
  const [pending, setPending] = useState(false);
  // The refused status, worded at render in the language shown.
  const [refused, setRefused] = useState<number | null>(null);
  // A load answered after a newer one would bring back an older run, whose id then filters
  // out the events of the newer one.
  const [load] = useState(() =>
    newestOnly<ScoringRun | null>((latest) => {
      if (!latest) return; // 404: never scored
      setRun(latest);
      setRunId(latest.id);
      const scoredIds = new Set(
        latest.results.filter((r) => r.status === "SCORED").map((r) => r.application_id),
      );
      setSelected((current) => {
        if (current.size === 0) return current;
        const next = new Set<string>();
        for (const id of current) {
          if (scoredIds.has(id)) next.add(id);
        }
        return next;
      });
    }),
  );

  useEffect(() => {
    load(apiFetch(`/api/jobs/${job.id}/scoring-runs/latest`).then((r) => (r.ok ? r.json() : null)));
  }, [job.id, version, syncVersion, load]);
  useProgressEvents(
    "scoring.result",
    (data) => {
      // Only this run's results: a stale task of an older run must not reload over it.
      if ((data as { run_id: string }).run_id === runId) setVersion((v) => v + 1);
    },
    () => setVersion((v) => v + 1),
  );
  useProgressEvents(
    "scoring.questions",
    (data) => {
      if ((data as { run_id: string }).run_id === runId) {
        setVersion((v) => v + 1);
        onActivity?.();
      }
    },
    () => setVersion((v) => v + 1),
  );
  // A new CV may replace a scored one.
  useProgressEvents("upload.item", (data) => {
    if ((data as { job_id: string }).job_id === job.id) setVersion((v) => v + 1);
  });

  async function onStart() {
    setPending(true);
    const response = await apiFetch(`/api/jobs/${job.id}/scoring-runs`, { method: "POST" });
    setPending(false);
    if (response.status === 401) return window.location.replace("/login");
    if (response.ok) {
      setRefused(null);
      setSelected(new Set());
      setShortlistStatus(null);
      setRunId((await response.json()).run_id);
      onActivity?.();
    } else {
      setRefused(response.status);
    }
    setVersion((v) => v + 1);
  }

  async function onRetryResult(applicationId: string) {
    if (!run) return;
    setRetryingAppId(applicationId);
    const response = await apiFetch(
      `/api/jobs/${job.id}/scoring-runs/${run.id}/results/${applicationId}/retry`,
      { method: "POST" },
    );
    setRetryingAppId(null);
    if (response.status === 401) return window.location.replace("/login");
    if (response.ok) {
      setRetryError(null);
      setRunId(run.id);
      setVersion((v) => v + 1);
      onActivity?.();
    } else {
      setRetryError(response.status);
    }
  }

  function toggleSelect(applicationId: string) {
    setShortlistStatus(null);
    setQuestionsStatus(null);
    setSelected((current) => {
      const next = new Set(current);
      if (!next.delete(applicationId)) next.add(applicationId);
      return next;
    });
  }

  const allResults = run?.results ?? [];
  const filteredResults = filterResults(allResults, filter);
  const topN = parseTopN(topNInput);
  const shortlistEligible = canConfirmShortlist(filteredResults, selected);
  const shortlistPayload = buildShortlistPayload(filteredResults, selected);
  const selectedCount = shortlistPayload.applications.length;
  const selectedQuestionIds = buildInterviewQuestionsPayload(filteredResults, selected);
  const questionsSelectionBlocker = interviewQuestionsSelectionError(t, filteredResults, selected);

  async function requestInterviewQuestions(applicationIds: string[], singleAppId?: string) {
    if (!run || applicationIds.length === 0) return;
    if (singleAppId) setGeneratingAppId(singleAppId);
    else setGeneratingQuestions(true);
    setQuestionsRetryError(null);
    const response = await apiFetch(
      `/api/jobs/${job.id}/scoring-runs/${run.id}/interview-questions`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ application_ids: applicationIds }),
      },
    );
    if (singleAppId) setGeneratingAppId(null);
    else setGeneratingQuestions(false);
    if (response.status === 401) return window.location.replace("/login");
    if (response.ok) {
      if (!singleAppId) setSelected(new Set());
      setQuestionsStatus({ kind: "queued", count: applicationIds.length });
      setRunId(run.id);
      setVersion((v) => v + 1);
      onActivity?.();
    } else {
      setQuestionsStatus({ kind: "error", status: response.status });
      if (response.status === 409) setVersion((v) => v + 1);
    }
  }

  async function onRetryQuestions(applicationId: string) {
    if (!run) return;
    setRetryingQuestionsAppId(applicationId);
    setQuestionsStatus(null);
    const response = await apiFetch(
      `/api/jobs/${job.id}/scoring-runs/${run.id}/results/${applicationId}/interview-questions/retry`,
      { method: "POST" },
    );
    setRetryingQuestionsAppId(null);
    if (response.status === 401) return window.location.replace("/login");
    if (response.ok) {
      setQuestionsRetryError(null);
      setRunId(run.id);
      setVersion((v) => v + 1);
      onActivity?.();
    } else {
      setQuestionsRetryError(response.status);
    }
  }

  const ranks = new Map<string, number>();
  let nextRank = 1;
  for (const result of allResults) {
    if (result.status === "SCORED") {
      ranks.set(result.application_id, nextRank++);
    }
  }

  function onSuggestTopN() {
    const suggested = suggestTopN(filteredResults, topN);
    setSelected(new Set(suggested));
    setShortlistStatus(suggested.length === 0 ? { kind: "emptyTopN" } : null);
  }

  async function onConfirmShortlist() {
    if (!run || shortlistPayload.applications.length === 0) return;
    setShortlisting(true);
    const response = await apiFetch(`/api/jobs/${job.id}/applications/stage`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(shortlistPayload),
    });
    setShortlisting(false);
    if (response.status === 401) return window.location.replace("/login");
    if (response.ok) {
      setSelected(new Set());
      setShortlistStatus({ kind: "success", count: shortlistPayload.applications.length });
      setVersion((v) => v + 1);
      onStageChanged?.();
    } else {
      setShortlistStatus({ kind: "error", status: response.status });
      if (response.status === 409) {
        setVersion((v) => v + 1);
        onStageChanged?.();
      }
    }
  }

  const blocker = scoreBlocker(t, job, applications, run);
  return (
    <section className="flex flex-col gap-4 border-t border-hairline-cloud pt-6">
      <h2 className="heading-display text-2xl font-semibold">{t("title")}</h2>
      {run && (
        <p className="text-sm">
          {t.rich("latestRun", {
            at: new Date(run.created_at).toLocaleString(locale),
            status: t(`runStatus.${run.status}`),
            model: run.model,
            ...run.weights,
            code: (chunks) => <code className="font-mono">{chunks}</code>,
          })}
        </p>
      )}
      {editable && (
        <>
          {blocker && (
            <p className="text-sm" role={run?.running ? "status" : undefined}>
              {blocker}
            </p>
          )}
          {refused !== null && <p role="alert">{t(START_ERRORS[refused] ?? "startFailed")}</p>}
          <button
            type="button"
            onClick={onStart}
            disabled={pending || blocker !== null}
            className="button-outline self-start"
          >
            {run ? t("rescore") : t("score")}
          </button>
        </>
      )}
      {!editable && !run && <p className="text-sm">{t("notScored")}</p>}
      {retryError !== null && (
        <p role="alert">{t(retryError === 402 ? "budgetExceeded" : "retryResultFailed")}</p>
      )}
      {questionsRetryError !== null && (
        <p role="alert">
          {t(questionsRetryError === 402 ? "budgetExceeded" : "questionsRetryFailed")}
        </p>
      )}
      {run && allResults.length > 0 && (
        <div
          role="region"
          aria-label={t("filterTitle")}
          className="flex flex-col gap-3 rounded-xl border border-hairline-cloud bg-surface-canvas-light p-4"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-semibold tracking-[0.2px] uppercase">{t("filterTitle")}</h3>
            <div className="flex items-center gap-3 text-sm">
              <span>
                {t("showingCount", { shown: filteredResults.length, total: allResults.length })}
              </span>
              {hasActiveFilter(filter) && (
                <button
                  type="button"
                  onClick={() => setFilter(DEFAULT_RESULT_FILTER)}
                  className="font-medium underline"
                >
                  {t("resetFilters")}
                </button>
              )}
            </div>
          </div>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {SCORE_FILTER_FIELDS.map(([field, labelKey]) => (
              <label key={field} className="flex flex-col gap-1 text-sm font-medium">
                {t(labelKey)}
                <input
                  type="number"
                  min={0}
                  max={100}
                  value={filter[field]}
                  onChange={(e) => setFilter({ ...filter, [field]: e.target.value })}
                  className="text-input"
                />
              </label>
            ))}
            <label className="flex flex-col gap-1 text-sm font-medium">
              {t("filterAnomalies")}
              <select
                value={filter.anomalies}
                onChange={(e) =>
                  setFilter({ ...filter, anomalies: e.target.value as AnomalyFilter })
                }
                className="text-input"
              >
                <option value="all">{t("anomaliesAll")}</option>
                <option value="none">{t("anomaliesNone")}</option>
                <option value="with">{t("anomaliesWith")}</option>
              </select>
            </label>
          </div>
        </div>
      )}
      {editable && run && allResults.length > 0 && (
        <div className="flex flex-col gap-3 rounded-xl border border-hairline-cloud bg-surface-canvas-light p-4">
          <div className="flex flex-wrap items-end gap-3">
            <label className="flex w-28 flex-col gap-1 text-sm font-medium">
              {t("topNLabel")}
              <input
                type="number"
                min={TOP_N_MIN}
                max={TOP_N_MAX}
                value={topNInput}
                onChange={(e) => setTopNInput(e.target.value)}
                className="text-input"
              />
            </label>
            <button type="button" onClick={onSuggestTopN} className="button-outline">
              {t("selectTopN", { count: topN })}
            </button>
            <button
              type="button"
              onClick={onConfirmShortlist}
              disabled={shortlisting || !shortlistEligible}
              className="button-outline"
            >
              {selectedCount > 0
                ? t("confirmShortlistCount", { count: selectedCount })
                : t("confirmShortlist")}
            </button>
            <button
              type="button"
              onClick={() => requestInterviewQuestions(selectedQuestionIds)}
              disabled={
                generatingQuestions ||
                selectedQuestionIds.length === 0 ||
                questionsSelectionBlocker !== null
              }
              className="button-outline"
            >
              {selectedQuestionIds.length > 0
                ? t("generateQuestionsCount", { count: selectedQuestionIds.length })
                : t("generateQuestions")}
            </button>
            {selectedQuestionIds.length > 0 && (
              <button
                type="button"
                onClick={() => {
                  setSelected(new Set());
                  setShortlistStatus(null);
                  setQuestionsStatus(null);
                }}
                className="font-medium underline"
              >
                {t("clearSelection")}
              </button>
            )}
          </div>
          {questionsSelectionBlocker && (
            <p role="alert" className="text-sm">
              {questionsSelectionBlocker}
            </p>
          )}
          {shortlistStatus?.kind === "success" && (
            <p role="status" className="text-sm">
              {t("shortlistedSuccess", { count: shortlistStatus.count })}
            </p>
          )}
          {shortlistStatus?.kind === "emptyTopN" && (
            <p role="status" className="text-sm">
              {t("noTopNCandidates")}
            </p>
          )}
          {shortlistStatus?.kind === "error" && (
            <p role="alert" className="text-sm">
              {shortlistError(t, shortlistStatus.status)}
            </p>
          )}
          {questionsStatus?.kind === "queued" && (
            <p role="status" className="text-sm">
              {t("questionsQueued", { count: questionsStatus.count })}
            </p>
          )}
          {questionsStatus?.kind === "error" && (
            <p role="alert" className="text-sm">
              {interviewQuestionsError(t, questionsStatus.status)}
            </p>
          )}
        </div>
      )}
      {run && allResults.length > 0 && filteredResults.length === 0 && (
        <p className="text-sm">{t("noFilterMatches")}</p>
      )}
      {filteredResults.map((result) => (
        <Result
          key={result.application_id}
          result={result}
          rank={ranks.get(result.application_id)}
          selectable={editable && result.status === "SCORED"}
          selected={selected.has(result.application_id)}
          onToggleSelect={() => toggleSelect(result.application_id)}
          retrying={retryingAppId === result.application_id}
          onRetry={editable ? () => onRetryResult(result.application_id) : undefined}
          generatingQuestions={generatingAppId === result.application_id}
          onGenerateQuestions={
            editable
              ? () => requestInterviewQuestions([result.application_id], result.application_id)
              : undefined
          }
          retryingQuestions={retryingQuestionsAppId === result.application_id}
          onRetryQuestions={editable ? () => onRetryQuestions(result.application_id) : undefined}
        />
      ))}
    </section>
  );
}

const REPORT_PARTS = [
  ["strengths", "Strengths"],
  ["gaps", "Gaps"],
  ["recommendations", "Recommendations"],
] as const;

export function Result({
  result,
  rank,
  selectable = false,
  selected = false,
  onToggleSelect,
  retrying = false,
  onRetry,
  generatingQuestions = false,
  onGenerateQuestions,
  retryingQuestions = false,
  onRetryQuestions,
}: {
  result: ScoreResult;
  rank?: number;
  selectable?: boolean;
  selected?: boolean;
  onToggleSelect?: () => void;
  retrying?: boolean;
  onRetry?: () => void;
  generatingQuestions?: boolean;
  onGenerateQuestions?: () => void;
  retryingQuestions?: boolean;
  onRetryQuestions?: () => void;
}) {
  const t = useTranslations("scoring");
  const pipelineT = useTranslations("pipeline");
  const name = result.full_name ?? t("candidate");
  const resultError = RESULT_ERRORS.find((code) => code === result.error_code);
  const rubric = result.rubric_grades;
  const report = result.fit_gap_report;
  return (
    <article
      className={`flex flex-col gap-4 rounded-xl border bg-surface-canvas-light p-6 ${
        selected ? "border-ink-deep" : "border-hairline-cloud"
      }`}
    >
      <header className="flex flex-wrap items-center gap-3">
        {selectable && (
          <input
            type="checkbox"
            aria-label={t("selectCandidate", { name })}
            checked={selected}
            onChange={onToggleSelect}
          />
        )}
        {rank !== undefined && (
          <span className="font-mono text-sm font-semibold">{t("rank", { rank })}</span>
        )}
        <h3 className="text-xl font-semibold">{name}</h3>
        <Badge>{pipelineT(`stage.${result.stage}`)}</Badge>
        {result.anomalies.length > 0 && (
          <Badge>{t("anomaliesBadge", { count: result.anomalies.length })}</Badge>
        )}
        {result.cv_document_id !== result.current_cv_document_id && <Badge>{t("cvChanged")}</Badge>}
      </header>
      {result.anomalies.length > 0 && (
        <div className="flex flex-col gap-1 border-l-4 border-accent-pink pl-3 text-sm">
          <p className="font-semibold">{t("anomaliesTitle")}</p>
          <ul className="list-disc space-y-1 pl-5">
            {result.anomalies.map((anomaly, i) => (
              <li key={i}>{anomaly}</li>
            ))}
          </ul>
        </div>
      )}
      {result.status === "PENDING" && <p role="status">{t("scoringOne")}</p>}
      {result.status === "FAILED" && (
        <div className="flex flex-wrap items-center gap-3">
          <p role="alert">{resultError ? t(`resultError.${resultError}`) : t("resultFailed")}</p>
          {onRetry && result.error_code === "LLM_UNAVAILABLE" && (
            <button
              type="button"
              disabled={retrying}
              onClick={onRetry}
              aria-label={t("retryResultCandidate", { name })}
              className="ml-auto button-outline"
            >
              {t("retryResult")}
            </button>
          )}
        </div>
      )}
      {result.status === "SCORED" && rubric && report && (
        <>
          <ScoreBreakdown score={result} />
          <InterviewQuestionsSection
            name={name}
            questionSet={result.interview_questions}
            generating={generatingQuestions}
            onGenerate={onGenerateQuestions}
            retrying={retryingQuestions}
            onRetry={onRetryQuestions}
          />
        </>
      )}
    </article>
  );
}

/** Shared 3-axis scores, Must-have Coverage, Experience Timeline, Rubric Reasons, and Fit-Gap
 * Report with quoted Evidence (FR-A1.3, FR-A1.6). */
export function ScoreBreakdown({ score }: { score: ScoreDetails }) {
  const t = useTranslations("scoring");
  const locale = useLocale();
  const {
    total_score: totalScore,
    technical_score: technicalScore,
    soft_skills_score: softSkillsScore,
    experience_score: experienceScore,
    must_have_coverage: mustHaveCoverage,
    must_have_detail: mustHaveDetail,
    experience_detail: experienceDetail,
    rubric_grades: rubricGrades,
    fit_gap_report: fitGapReport,
  } = score;
  if (!rubricGrades || !fitGapReport) return null;
  return (
    <>
      <div className="grid gap-4 sm:grid-cols-4">
        <Score label="Total" value={totalScore} />
        <Score label="Technical Fit" value={technicalScore} />
        <Score label="Soft-Skill Claims" value={softSkillsScore}>
          <Badge>{t("verifyInInterview")}</Badge>
        </Score>
        <Score label="Experience Fit" value={experienceScore} />
      </div>

      {mustHaveDetail && (
        <div className="flex flex-col gap-1 text-sm">
          <p className="font-medium">
            {t("coverage", {
              percent: Math.round((mustHaveCoverage ?? 0) * 100),
              matched: mustHaveDetail.matched.length,
              all: mustHaveDetail.matched.length + mustHaveDetail.missing.length,
            })}
          </p>
          {mustHaveDetail.matches ? (
            <ul className="flex flex-col gap-1">
              {mustHaveDetail.matches.map((match) => (
                <li key={match.must_have}>
                  {t("match", {
                    mustHave: match.must_have,
                    cvSkill: match.cv_skill,
                    method: t(`matchMethod.${match.method}`, {
                      similarity:
                        match.similarity?.toLocaleString(locale, {
                          maximumFractionDigits: 2,
                        }) ?? "",
                    }),
                  })}
                </li>
              ))}
            </ul>
          ) : (
            <p>{t("matched", { skills: mustHaveDetail.matched.join(", ") || "—" })}</p>
          )}
          <p>{t("missing", { skills: mustHaveDetail.missing.join(", ") || "—" })}</p>
        </div>
      )}

      {experienceDetail && (
        <div className="flex flex-col gap-1 text-sm">
          <p className="font-medium">
            {t("timeline", {
              years: (experienceDetail.total_months / 12).toLocaleString(locale, {
                maximumFractionDigits: 1,
              }),
            })}
          </p>
          <ul className="flex flex-col gap-1">
            {experienceDetail.entries.map((entry, i) => (
              <li key={i}>
                {t("timelineEntry", { ...written(entry), months: entry.months ?? 0 })}
              </li>
            ))}
            {experienceDetail.unreadable.map((entry, i) => (
              <li key={`unreadable-${i}`}>{t("timelineUnreadable", written(entry))}</li>
            ))}
          </ul>
        </div>
      )}

      <Part title={t("reasons")}>
        {(
          [
            ["technical", "Technical"],
            ["soft_skills", "Soft-Skill Claims"],
            ["experience", "Experience"],
          ] as const
        ).map(([axis, label]) => (
          <Item key={axis} claim={rubricGrades[axis]}>
            {label} {rubricGrades[axis].grade}/5: {rubricGrades[axis].reason}
          </Item>
        ))}
      </Part>
      {REPORT_PARTS.map(([part, title]) => (
        <Part key={part} title={title}>
          {fitGapReport[part].map((claim, i) => (
            <Item key={i} claim={claim}>
              {claim.text}
            </Item>
          ))}
        </Part>
      ))}
    </>
  );
}

export function InterviewQuestionsSection({
  name,
  questionSet,
  generating,
  onGenerate,
  retrying,
  onRetry,
}: {
  name: string;
  questionSet: InterviewQuestionSet | null;
  generating: boolean;
  onGenerate?: () => void;
  retrying: boolean;
  onRetry?: () => void;
}) {
  const t = useTranslations("scoring");
  const retryable = canRetryInterviewQuestions(questionSet);
  const errorKey = QUESTIONS_ERRORS.find((code) => code === questionSet?.error_code);
  const showGenerateButton =
    onGenerate !== undefined && questionSet?.status !== "PENDING" && !retryable;

  if (questionSet === null && !showGenerateButton) {
    return null;
  }

  return (
    <div className="flex flex-col gap-3 border-t border-hairline-cloud pt-4">
      <div className="flex flex-wrap items-center gap-3">
        <h4 className="font-semibold">{t("questionsTitle")}</h4>
        {showGenerateButton && (
          <button
            type="button"
            disabled={generating}
            onClick={onGenerate}
            aria-label={t("generateQuestionsCandidate", { name })}
            className="ml-auto button-outline"
          >
            {questionSet?.status === "SUCCEEDED"
              ? t("regenerateQuestions")
              : t("generateQuestionsOne")}
          </button>
        )}
      </div>
      {questionSet === null && <p className="text-sm">{t("questionsEmpty")}</p>}
      {questionSet?.status === "PENDING" && (
        <p role="status" className="text-sm">
          {t("questionsGenerating")}
        </p>
      )}
      {questionSet?.status === "FAILED" && (
        <div className="flex flex-wrap items-center gap-3">
          <p role="alert" className="text-sm">
            {errorKey ? t(`questionsError.${errorKey}`) : t("questionsFailed")}
          </p>
          {onRetry && retryable && (
            <button
              type="button"
              disabled={retrying}
              onClick={onRetry}
              aria-label={t("retryQuestionsCandidate", { name })}
              className="ml-auto button-outline"
            >
              {t("retryQuestions")}
            </button>
          )}
        </div>
      )}
      {questionSet?.status === "SUCCEEDED" && questionSet.questions && (
        <ol className="flex flex-col gap-3">
          {questionSet.questions.map((item, idx) => (
            <li
              key={idx}
              className="flex flex-col gap-2 rounded-lg border border-hairline-cloud p-4 text-sm"
            >
              <div className="flex flex-wrap items-center gap-2">
                <Badge>{t(`questionTarget.${item.target_type}`)}</Badge>
                <span className="font-medium">{item.target_text}</span>
              </div>
              <dl className="flex flex-col gap-2">
                <div>
                  <dt className="text-xs font-semibold tracking-[0.2px] uppercase">
                    {t("questionStarLabel")}
                  </dt>
                  <dd className="font-medium">{item.question}</dd>
                </div>
                <div>
                  <dt className="text-xs font-semibold tracking-[0.2px] uppercase">
                    {t("questionPurposeLabel")}
                  </dt>
                  <dd>{item.purpose}</dd>
                </div>
                <div>
                  <dt className="text-xs font-semibold tracking-[0.2px] uppercase">
                    {t("questionFollowUpLabel")}
                  </dt>
                  <dd>{item.follow_up}</dd>
                </div>
                <div>
                  <dt className="text-xs font-semibold tracking-[0.2px] uppercase">
                    {t("questionSignalsLabel")}
                  </dt>
                  <dd>{item.good_answer_signals}</dd>
                </div>
              </dl>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

/** A work history entry's words as the CV writes them, a dash for what it leaves out. */
function written(entry: TimelineEntry) {
  return {
    title: entry.title ?? "—",
    company: entry.company ?? "—",
    start: entry.start ?? "—",
    end: entry.end ?? "—",
  };
}

function Score({
  label,
  value,
  children,
}: {
  label: string;
  value: number | null;
  children?: ReactNode;
}) {
  const locale = useLocale();
  return (
    <div className="flex flex-col gap-1">
      <span className="text-sm font-medium">{label}</span>
      <span className="text-3xl font-semibold">
        {value === null ? "—" : value.toLocaleString(locale, { maximumFractionDigits: 2 })}
      </span>
      {children}
    </div>
  );
}

function Part({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-2">
      <h4 className="font-semibold">{title}</h4>
      <ul className="flex flex-col gap-2">{children}</ul>
    </div>
  );
}

/** A claim with the Evidence quoted for it, flagged when none was found in the source. */
function Item({ claim, children }: { claim: Claim; children: ReactNode }) {
  const t = useTranslations("scoring");
  return (
    <li className="flex flex-col gap-1 text-sm">
      <span className="flex flex-wrap items-center gap-2">
        {children}
        {!claim.grounded && <Badge>{t("noEvidence")}</Badge>}
      </span>
      {claim.evidence.map((quote, i) => (
        <q key={i} className="border-l-2 border-hairline-cloud pl-3 italic">
          {quote}
        </q>
      ))}
    </li>
  );
}
