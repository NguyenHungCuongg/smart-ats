"use client";

import { useLocale, useTranslations } from "next-intl";
import { useEffect, useState } from "react";

import { apiFetch } from "../../auth";
import { Badge } from "../../badge";
import { useProgressEvents } from "../../events";
import type { Job } from "../criteria";
import {
  REDISCOVERY_TOP_K_DEFAULT,
  REDISCOVERY_TOP_K_MAX,
  REDISCOVERY_TOP_K_MIN,
  type RediscoveryCandidate,
  type RediscoveryResponse,
  canRetryRediscoveryScore,
  formatSimilarity,
  isRediscoveryResultForJob,
  parseTopK,
  rediscoveryAddError,
  rediscoveryLoadError,
  rediscoveryRetryError,
  rediscoveryScoreError,
  toggleAllSelection,
  toggleSelection,
} from "../rediscovery";
import { newestOnly } from "../scoring";
import { RESULT_ERRORS, ScoreBreakdown } from "./scoring";

/** Talent Rediscovery on the Job detail page (FR-A1.6, FR-A1.3).
 * Visible only to Company Admins and Recruiters (hidden from Reviewers by the page).
 * Searches Talent Pool Candidates and optionally runs Top K 3-axis deep scoring without creating
 * Applications or sending emails; explicit selection adds chosen Candidates to the Job at Stage
 * SCREENING with source = REDISCOVERY. */
export function Rediscovery({
  job,
  editable,
  syncVersion = 0,
  onAdded,
  onActivity,
  initialCandidates = null,
  initialScoringRunning = false,
}: {
  job: Job;
  /** False when the Job is ARCHIVED (read-only). */
  editable: boolean;
  /** Bumped by sibling sections (e.g. Campaign APPROVE) to refresh loaded pool state. */
  syncVersion?: number;
  /** Called after adding Candidates so sibling Pipeline, Scoring and Activity sections reload. */
  onAdded?: () => void;
  /** Called when Top K scoring starts or retries so the Job Activity Timeline reloads. */
  onActivity?: () => void;
  /** Optional initial list for deterministic SSR tests; runtime loads on demand via API. */
  initialCandidates?: RediscoveryCandidate[] | null;
  /** Optional initial scoring_running state for deterministic SSR tests. */
  initialScoringRunning?: boolean;
}) {
  const t = useTranslations("rediscovery");
  const scoringT = useTranslations("scoring");
  const locale = useLocale();
  const [candidates, setCandidates] = useState<RediscoveryCandidate[] | null>(initialCandidates);
  const [scoringRunning, setScoringRunning] = useState(initialScoringRunning);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [topKInput, setTopKInput] = useState(String(REDISCOVERY_TOP_K_DEFAULT));
  const [loading, setLoading] = useState(false);
  const [adding, setAdding] = useState(false);
  const [startingScore, setStartingScore] = useState(false);
  const [retryingCandidateId, setRetryingCandidateId] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<number | null>(null);
  const [addError, setAddError] = useState<number | null>(null);
  const [scoreError, setScoreError] = useState<number | null>(null);
  const [retryError, setRetryError] = useState<number | null>(null);
  const [addedCount, setAddedCount] = useState<number | null>(null);
  const [queuedScoreCount, setQueuedScoreCount] = useState<number | null>(null);

  const [applyLoaded] = useState(() =>
    newestOnly<RediscoveryResponse | null>((payload) => {
      if (!payload) return;
      setCandidates(payload.candidates);
      setScoringRunning(payload.scoring_running);
      const present = new Set(payload.candidates.map((c) => c.candidate_id));
      setSelected((current) => {
        if (current.size === 0) return current;
        const next = new Set<string>();
        for (const id of current) {
          if (present.has(id)) next.add(id);
        }
        return next;
      });
    }),
  );

  function refreshPool() {
    void applyLoaded(
      apiFetch(`/api/jobs/${job.id}/rediscovery`).then((r) =>
        r.ok ? (r.json() as Promise<RediscoveryResponse>) : null,
      ),
    );
  }

  useEffect(() => {
    if (syncVersion > 0 && candidates !== null) {
      refreshPool();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [syncVersion]);

  useProgressEvents(
    "rediscovery.result",
    (data) => {
      if (isRediscoveryResultForJob(data, job.id)) {
        refreshPool();
      }
    },
    () => {
      if (candidates !== null) refreshPool();
    },
  );

  const confirmed = job.criteria_confirmed_at !== null;
  const topK = parseTopK(topKInput);
  const hasPendingScore =
    scoringRunning || (candidates?.some((c) => c.score?.status === "PENDING") ?? false);
  const allSelected =
    candidates !== null &&
    candidates.length > 0 &&
    candidates.every((c) => selected.has(c.candidate_id));

  const ranks = new Map<string, number>();
  let nextRank = 1;
  if (candidates) {
    for (const candidate of candidates) {
      if (candidate.score?.status === "SCORED") {
        ranks.set(candidate.candidate_id, nextRank++);
      }
    }
  }

  async function searchPool() {
    setLoading(true);
    setLoadError(null);
    setAddError(null);
    setScoreError(null);
    setRetryError(null);
    setAddedCount(null);
    setQueuedScoreCount(null);
    const response = await apiFetch(`/api/jobs/${job.id}/rediscovery`);
    setLoading(false);
    if (response.status === 401) return window.location.replace("/login");
    if (!response.ok) {
      setLoadError(response.status);
      return;
    }
    const payload: RediscoveryResponse = await response.json();
    setCandidates(payload.candidates);
    setScoringRunning(payload.scoring_running);
    setSelected(new Set());
  }

  async function scoreTopK() {
    if (!editable || hasPendingScore) return;
    setStartingScore(true);
    setScoreError(null);
    setRetryError(null);
    setQueuedScoreCount(null);
    const response = await apiFetch(`/api/jobs/${job.id}/rediscovery/score`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ top_k: topK }),
    });
    setStartingScore(false);
    if (response.status === 401) return window.location.replace("/login");
    if (!response.ok) {
      setScoreError(response.status);
      if (response.status === 409) refreshPool();
      return;
    }
    const payload: { candidate_ids: string[] } = await response.json();
    setQueuedScoreCount(payload.candidate_ids.length);
    setScoringRunning(true);
    onActivity?.();
    refreshPool();
  }

  async function retryCandidateScore(candidateId: string) {
    if (!editable) return;
    setRetryingCandidateId(candidateId);
    setRetryError(null);
    const response = await apiFetch(`/api/jobs/${job.id}/rediscovery/scores/${candidateId}/retry`, {
      method: "POST",
    });
    setRetryingCandidateId(null);
    if (response.status === 401) return window.location.replace("/login");
    if (!response.ok) {
      setRetryError(response.status);
      return;
    }
    setScoringRunning(true);
    onActivity?.();
    refreshPool();
  }

  async function addSelected() {
    if (!editable || selected.size === 0) return;
    setAdding(true);
    setAddError(null);
    setAddedCount(null);
    const ids = [...selected];
    const response = await apiFetch(`/api/jobs/${job.id}/rediscovery/applications`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ candidate_ids: ids }),
    });
    setAdding(false);
    if (response.status === 401) return window.location.replace("/login");
    if (!response.ok) {
      setAddError(response.status);
      return;
    }
    setAddedCount(ids.length);
    setSelected(new Set());
    setCandidates((prev) =>
      prev ? prev.filter((candidate) => !ids.includes(candidate.candidate_id)) : prev,
    );
    onAdded?.();
    refreshPool();
  }

  return (
    <section
      aria-label={t("title")}
      className="flex flex-col gap-4 border-t border-hairline-cloud pt-6"
    >
      <div className="flex flex-col gap-1">
        <h2 className="heading-display text-2xl font-semibold">{t("title")}</h2>
        <p className="text-sm">{t("description")}</p>
      </div>

      {!confirmed ? (
        <p className="text-sm">{t("confirmCriteriaFirst")}</p>
      ) : (
        <>
          {!editable && <p className="text-sm">{t("archivedReadOnly")}</p>}
          <div className="flex flex-wrap items-end gap-3">
            <button
              type="button"
              onClick={searchPool}
              disabled={!editable || loading || adding}
              className="button-outline"
            >
              {loading ? t("searching") : candidates === null ? t("search") : t("refresh")}
            </button>
            {candidates !== null && candidates.length > 0 && (
              <>
                <label className="flex w-36 flex-col gap-1 text-sm font-medium">
                  {t("topKLabel")}
                  <input
                    type="number"
                    min={REDISCOVERY_TOP_K_MIN}
                    max={REDISCOVERY_TOP_K_MAX}
                    value={topKInput}
                    disabled={!editable || startingScore || hasPendingScore || adding}
                    onChange={(e) => setTopKInput(e.target.value)}
                    className="text-input"
                  />
                </label>
                <button
                  type="button"
                  onClick={scoreTopK}
                  disabled={!editable || startingScore || hasPendingScore || adding || loading}
                  className="button-outline"
                >
                  {startingScore ? t("scoringStart") : t("scoreTopK", { count: topK })}
                </button>
                <button
                  type="button"
                  onClick={addSelected}
                  disabled={!editable || selected.size === 0 || adding}
                  className="button-outline"
                >
                  {adding
                    ? t("adding")
                    : selected.size > 0
                      ? t("addToJobCount", { count: selected.size })
                      : t("addToJob")}
                </button>
              </>
            )}
          </div>

          {hasPendingScore && (
            <p role="status" className="text-sm">
              {t("scoringRunning")}
            </p>
          )}
          {loadError !== null && <p role="alert">{rediscoveryLoadError(t, loadError)}</p>}
          {scoreError !== null && <p role="alert">{rediscoveryScoreError(t, scoreError)}</p>}
          {retryError !== null && <p role="alert">{rediscoveryRetryError(t, retryError)}</p>}
          {addError !== null && <p role="alert">{rediscoveryAddError(t, addError)}</p>}
          {queuedScoreCount !== null && (
            <p role="status">{t("scoringQueued", { count: queuedScoreCount })}</p>
          )}
          {addedCount !== null && <p role="status">{t("addedSuccess", { count: addedCount })}</p>}

          {candidates !== null &&
            (candidates.length === 0 ? (
              <p className="text-sm">{t("empty")}</p>
            ) : (
              <div className="flex flex-col gap-3">
                <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                  <label className="flex items-center gap-2 font-medium">
                    <input
                      type="checkbox"
                      checked={allSelected}
                      disabled={!editable || adding}
                      onChange={() => setSelected(toggleAllSelection(selected, candidates))}
                    />
                    {t("selectAll")}
                  </label>
                  <span>{t("foundCount", { count: candidates.length })}</span>
                </div>
                <ul aria-label={t("candidateList")} className="flex flex-col gap-3">
                  {candidates.map((candidate) => {
                    const name = candidate.full_name || t("unnamed");
                    const checked = selected.has(candidate.candidate_id);
                    const rank = ranks.get(candidate.candidate_id);
                    const score = candidate.score;
                    const errorKey = RESULT_ERRORS.find((code) => code === score?.error_code);
                    const retryable = canRetryRediscoveryScore(score);
                    return (
                      <li
                        key={candidate.candidate_id}
                        className={`flex flex-col gap-4 rounded-xl border bg-surface-canvas-light p-4 ${
                          checked ? "border-ink-deep" : "border-hairline-cloud"
                        }`}
                      >
                        <div className="flex flex-wrap items-start justify-between gap-3">
                          <label className="flex min-w-0 flex-1 items-start gap-3">
                            <input
                              type="checkbox"
                              checked={checked}
                              disabled={!editable || adding}
                              aria-label={t("selectCandidate", { name })}
                              onChange={() =>
                                setSelected(toggleSelection(selected, candidate.candidate_id))
                              }
                              className="mt-1"
                            />
                            <div className="flex min-w-0 flex-col gap-0.5">
                              <div className="flex flex-wrap items-center gap-2">
                                {rank !== undefined && (
                                  <span className="font-mono text-sm font-semibold">
                                    {scoringT("rank", { rank })}
                                  </span>
                                )}
                                <span className="truncate font-semibold text-ink-deep">{name}</span>
                                {candidate.stale_score && <Badge>{t("staleScore")}</Badge>}
                                {candidate.anomalies.length > 0 && (
                                  <Badge>
                                    {scoringT("anomaliesBadge", {
                                      count: candidate.anomalies.length,
                                    })}
                                  </Badge>
                                )}
                              </div>
                              {candidate.email && (
                                <span className="truncate text-sm text-ink-deep">
                                  {candidate.email}
                                </span>
                              )}
                              <span className="truncate font-mono text-sm text-accent-violet-mid">
                                {candidate.file_name}
                              </span>
                              <span className="text-sm text-accent-violet-mid">
                                {t("lastActivity", {
                                  date: new Date(candidate.last_activity_at).toLocaleDateString(
                                    locale,
                                  ),
                                })}
                              </span>
                            </div>
                          </label>
                          <div className="flex shrink-0 items-center gap-2">
                            <Badge>
                              {t("similarity", {
                                percent: formatSimilarity(candidate.similarity, locale),
                              })}
                            </Badge>
                          </div>
                        </div>

                        {candidate.anomalies.length > 0 && (
                          <div className="flex flex-col gap-1 border-l-4 border-accent-pink pl-3 text-sm">
                            <p className="font-semibold">{scoringT("anomaliesTitle")}</p>
                            <ul className="list-disc space-y-1 pl-5">
                              {candidate.anomalies.map((anomaly, i) => (
                                <li key={i}>{anomaly}</li>
                              ))}
                            </ul>
                          </div>
                        )}

                        {score?.status === "PENDING" && (
                          <p role="status" className="text-sm">
                            {t("scoringOne")}
                          </p>
                        )}

                        {score?.status === "FAILED" && (
                          <div className="flex flex-wrap items-center gap-3">
                            <p role="alert" className="text-sm">
                              {errorKey
                                ? scoringT(`resultError.${errorKey}`)
                                : scoringT("resultFailed")}
                            </p>
                            {editable && retryable && (
                              <button
                                type="button"
                                disabled={retryingCandidateId === candidate.candidate_id}
                                onClick={() => retryCandidateScore(candidate.candidate_id)}
                                aria-label={t("retryScoreCandidate", { name })}
                                className="ml-auto button-outline"
                              >
                                {t("retryScore")}
                              </button>
                            )}
                          </div>
                        )}

                        {score?.status === "SCORED" &&
                          score.rubric_grades &&
                          score.fit_gap_report && (
                            <details
                              open
                              className="flex flex-col gap-4 border-t border-hairline-cloud pt-4"
                            >
                              <summary className="cursor-pointer text-sm font-medium text-ink-deep select-none">
                                {t("scoreDetailsToggle")}
                              </summary>
                              <div className="mt-4 flex flex-col gap-4">
                                <ScoreBreakdown score={score} />
                              </div>
                            </details>
                          )}
                      </li>
                    );
                  })}
                </ul>
              </div>
            ))}
        </>
      )}
    </section>
  );
}
