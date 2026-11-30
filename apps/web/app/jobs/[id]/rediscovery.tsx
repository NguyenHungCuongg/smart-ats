"use client";

import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";

import { apiFetch } from "../../auth";
import { Badge } from "../../badge";
import type { Job } from "../criteria";
import {
  type RediscoveryCandidate,
  type RediscoveryResponse,
  formatSimilarity,
  rediscoveryAddError,
  rediscoveryLoadError,
  toggleAllSelection,
  toggleSelection,
} from "../rediscovery";

/** Talent Rediscovery on the Job detail page (FR-A1.6).
 * Visible only to Company Admins and Recruiters (hidden from Reviewers by the page).
 * Searches Talent Pool Candidates without creating Applications or sending emails; explicit
 * selection adds chosen Candidates to the Job at Stage SCREENING with source = REDISCOVERY. */
export function Rediscovery({
  job,
  editable,
  onAdded,
  initialCandidates = null,
}: {
  job: Job;
  /** False when the Job is ARCHIVED (read-only). */
  editable: boolean;
  /** Called after adding Candidates so sibling Pipeline, Scoring and Activity sections reload. */
  onAdded?: () => void;
  /** Optional initial list for deterministic SSR tests; runtime loads on demand via API. */
  initialCandidates?: RediscoveryCandidate[] | null;
}) {
  const t = useTranslations("rediscovery");
  const locale = useLocale();
  const [candidates, setCandidates] = useState<RediscoveryCandidate[] | null>(initialCandidates);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [loading, setLoading] = useState(false);
  const [adding, setAdding] = useState(false);
  const [loadError, setLoadError] = useState<number | null>(null);
  const [addError, setAddError] = useState<number | null>(null);
  const [addedCount, setAddedCount] = useState<number | null>(null);

  const confirmed = job.criteria_confirmed_at !== null;
  const allSelected =
    candidates !== null &&
    candidates.length > 0 &&
    candidates.every((c) => selected.has(c.candidate_id));

  async function searchPool() {
    setLoading(true);
    setLoadError(null);
    setAddError(null);
    setAddedCount(null);
    const response = await apiFetch(`/api/jobs/${job.id}/rediscovery`);
    setLoading(false);
    if (response.status === 401) return window.location.replace("/login");
    if (!response.ok) {
      setLoadError(response.status);
      return;
    }
    const payload: RediscoveryResponse = await response.json();
    setCandidates(payload.candidates);
    setSelected(new Set());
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
    // Refresh from server so the next eligible Candidate enters Top 50 if available.
    const refreshed = await apiFetch(`/api/jobs/${job.id}/rediscovery`);
    if (refreshed.ok) {
      const payload: RediscoveryResponse = await refreshed.json();
      setCandidates(payload.candidates);
    }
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
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              onClick={searchPool}
              disabled={!editable || loading || adding}
              className="button-outline"
            >
              {loading ? t("searching") : candidates === null ? t("search") : t("refresh")}
            </button>
            {candidates !== null && candidates.length > 0 && (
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
            )}
          </div>

          {loadError !== null && <p role="alert">{rediscoveryLoadError(t, loadError)}</p>}
          {addError !== null && <p role="alert">{rediscoveryAddError(t, addError)}</p>}
          {addedCount !== null && <p role="status">{t("addedSuccess", { count: addedCount })}</p>}

          {candidates !== null &&
            (candidates.length === 0 ? (
              <p className="text-sm">{t("empty")}</p>
            ) : (
              <div className="flex flex-col gap-2">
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
                <ul
                  aria-label={t("candidateList")}
                  className="flex flex-col divide-y divide-hairline-cloud rounded-xl border border-hairline-cloud bg-surface-canvas-light"
                >
                  {candidates.map((candidate) => {
                    const name = candidate.full_name || t("unnamed");
                    const checked = selected.has(candidate.candidate_id);
                    return (
                      <li
                        key={candidate.candidate_id}
                        className="flex flex-wrap items-center justify-between gap-3 px-4 py-3"
                      >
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
                            <span className="truncate font-semibold text-ink-deep">{name}</span>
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
