"use client";

import { useLocale, useTranslations } from "next-intl";
import { type FormEvent, useEffect, useState } from "react";

import { apiFetch } from "../../auth";
import { Badge } from "../../badge";
import { useProgressEvents } from "../../events";
import type { Job } from "../criteria";
import {
  CAMPAIGN_COST_CAP_DEFAULT,
  CAMPAIGN_COST_CAP_MAX,
  CAMPAIGN_MAX_REVISE_ROUNDS,
  CAMPAIGN_PHASES,
  CAMPAIGN_TARGET_DEFAULT,
  CAMPAIGN_TARGET_MAX,
  CAMPAIGN_TARGET_MIN,
  type CampaignDecision,
  type CampaignDetail,
  type CampaignEvent,
  type CampaignProposal,
  type CampaignSummary,
  campaignCancelError,
  campaignDecisionError,
  campaignPhaseIndex,
  campaignStartError,
  canReviseCampaign,
  isCampaignActive,
  isCampaignEventForJob,
  isCampaignRunning,
  isExpiredCheckpoint,
  knownCampaignErrorCode,
  knownCampaignTool,
  knownEscalationCode,
  knownReflectionDecision,
  knownToolStatus,
  parseCostCapUsd,
  parseTargetCount,
  selectableProposalIds,
  toggleProposalId,
} from "../campaign";
import { newestOnly } from "../scoring";
import { InterviewQuestionsSection, ScoreBreakdown } from "./scoring";

/** Smart Recruitment Agent — Campaign Orchestrator section on the Job detail page (FR-A0).
 * Recruiters and Company Admins start, follow live via SSE, and cancel Campaigns, and inspect
 * the Checkpoint Shortlist proposals or Escalation alert. Assigned Reviewers see a read-only view
 * without contact fields or action buttons; archived Jobs lock Campaign creation. */
export function Campaign({
  job,
  editable,
  onActivity,
  onJobUpdated,
  initialCampaign = null,
  initialHistory = [],
}: {
  job: Job;
  /** True only for Company Admin / Recruiter on a non-ARCHIVED Job. */
  editable: boolean;
  /** Called when starting, cancelling, deciding, or receiving SSE updates. */
  onActivity?: () => void;
  /** Called when the Campaign updates Job/Pipeline/Scoring/Rediscovery state. */
  onJobUpdated?: () => void;
  /** Initial Campaign for deterministic SSR tests; runtime loads latest from API. */
  initialCampaign?: CampaignDetail | null;
  /** Initial Campaign history for deterministic SSR tests; runtime loads from API. */
  initialHistory?: CampaignSummary[];
}) {
  const t = useTranslations("campaign");
  const stageName = useTranslations("pipeline.stage");
  const locale = useLocale();

  const [campaign, setCampaign] = useState<CampaignDetail | null>(initialCampaign);
  const [history, setHistory] = useState<CampaignSummary[]>(initialHistory);
  const [selectedHistoryId, setSelectedHistoryId] = useState<string | null>(null);
  const [brief, setBrief] = useState("");
  const [targetInput, setTargetInput] = useState(String(CAMPAIGN_TARGET_DEFAULT));
  const [costCapInput, setCostCapInput] = useState(String(CAMPAIGN_COST_CAP_DEFAULT));
  const [starting, setStarting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [deciding, setDeciding] = useState<CampaignDecision | null>(null);
  const [startError, setStartError] = useState<number | null>(null);
  const [cancelError, setCancelError] = useState<number | null>(null);
  const [decisionError, setDecisionError] = useState<{
    status: number;
    code: string | null;
  } | null>(null);
  const [reviseBrief, setReviseBrief] = useState(initialCampaign?.brief ?? "");
  const [selectedProposalIds, setSelectedProposalIds] = useState<Set<string>>(
    () => new Set(initialCampaign ? selectableProposalIds(initialCampaign.proposals) : []),
  );
  const [selectionKey, setSelectionKey] = useState<string>(
    initialCampaign ? `${initialCampaign.id}:${initialCampaign.checkpoint_at ?? ""}` : "",
  );
  const [version, setVersion] = useState(0);
  const [historyVersion, setHistoryVersion] = useState(0);

  const [applyLoaded] = useState(() =>
    newestOnly<CampaignDetail | null>((loaded) => {
      if (loaded !== null) setCampaign(loaded);
    }),
  );

  const [applyHistory] = useState(() =>
    newestOnly<CampaignSummary[] | null>((loaded) => {
      if (loaded !== null) setHistory(loaded);
    }),
  );

  useEffect(() => {
    const endpoint = selectedHistoryId
      ? `/api/jobs/${job.id}/campaigns/${selectedHistoryId}`
      : `/api/jobs/${job.id}/campaigns/latest`;
    void applyLoaded(
      apiFetch(endpoint).then((r) => (r.ok ? (r.json() as Promise<CampaignDetail>) : null)),
    );
  }, [job.id, selectedHistoryId, version, applyLoaded]);

  useEffect(() => {
    void applyHistory(
      apiFetch(`/api/jobs/${job.id}/campaigns`).then((r) =>
        r.ok ? (r.json() as Promise<CampaignSummary[]>) : null,
      ),
    );
  }, [job.id, historyVersion, applyHistory]);

  // Reset Checkpoint proposal selection and Revise Brief whenever a new Checkpoint arrives.
  const nextSelectionKey = campaign ? `${campaign.id}:${campaign.checkpoint_at ?? ""}` : "";
  if (nextSelectionKey !== selectionKey) {
    setSelectionKey(nextSelectionKey);
    setSelectedProposalIds(new Set(campaign ? selectableProposalIds(campaign.proposals) : []));
    setReviseBrief(campaign?.brief ?? "");
    setDecisionError(null);
  }

  useProgressEvents(
    "campaign.status",
    (data) => {
      if (!isCampaignEventForJob(data, job.id)) return;
      setVersion((v) => v + 1);
      setHistoryVersion((v) => v + 1);
      onActivity?.();
      const status = (data as { status?: string }).status;
      if (
        status === "AWAITING_DECISION" ||
        status === "APPROVED" ||
        status === "REJECTED" ||
        status === "FAILED" ||
        status === "CANCELLED"
      ) {
        onJobUpdated?.();
      }
    },
    () => {
      setVersion((v) => v + 1);
      setHistoryVersion((v) => v + 1);
    },
  );

  const viewingHistory = selectedHistoryId !== null;
  const active = campaign !== null && isCampaignActive(campaign.status);
  const running = campaign !== null && isCampaignRunning(campaign.status);
  const phaseIdx = campaign ? campaignPhaseIndex(campaign.status) : -1;
  const shortlistProposals = (campaign?.proposals ?? []).filter((p) => p.kind === "SHORTLIST");
  const rediscoveryProposals = (campaign?.proposals ?? []).filter((p) => p.kind === "REDISCOVERY");
  const whatIfProposals = (campaign?.proposals ?? []).filter((p) => p.kind === "WHAT_IF");
  const selectableTotal = shortlistProposals.length + rediscoveryProposals.length;
  const canDecide =
    editable && !viewingHistory && campaign !== null && campaign.status === "AWAITING_DECISION";
  const reviseAllowed = campaign !== null && canReviseCampaign(campaign);
  const finishedHistory = history.filter((item) => !isCampaignActive(item.status));
  const showProposals =
    campaign !== null &&
    (campaign.status === "AWAITING_DECISION" ||
      ((campaign.status === "APPROVED" || campaign.status === "REJECTED") &&
        campaign.proposals.length > 0));

  async function onStart(event: FormEvent) {
    event.preventDefault();
    if (!editable || active || !brief.trim()) return;
    setStarting(true);
    setStartError(null);
    setCancelError(null);
    const response = await apiFetch(`/api/jobs/${job.id}/campaigns`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        brief: brief.trim(),
        target_count: parseTargetCount(targetInput),
        cost_cap_usd: parseCostCapUsd(costCapInput),
      }),
    });
    setStarting(false);
    if (response.status === 401) return window.location.replace("/login");
    if (!response.ok) {
      setStartError(response.status);
      if (response.status === 409) setVersion((v) => v + 1);
      return;
    }
    setBrief("");
    setSelectedHistoryId(null);
    setVersion((v) => v + 1);
    setHistoryVersion((v) => v + 1);
    onActivity?.();
  }

  async function onCancel() {
    if (!editable || !campaign || !active) return;
    setCancelling(true);
    setCancelError(null);
    const response = await apiFetch(`/api/jobs/${job.id}/campaigns/${campaign.id}/cancel`, {
      method: "POST",
    });
    setCancelling(false);
    if (response.status === 401) return window.location.replace("/login");
    if (!response.ok) {
      setCancelError(response.status);
      if (response.status === 409) setVersion((v) => v + 1);
      return;
    }
    setCampaign((await response.json()) as CampaignDetail);
    setHistoryVersion((v) => v + 1);
    onActivity?.();
  }

  async function submitDecision(decision: CampaignDecision) {
    if (!canDecide || !campaign || deciding !== null) return;
    if (decision === "REVISE" && !reviseAllowed) return;
    setDeciding(decision);
    setDecisionError(null);
    const body: Record<string, unknown> = { decision };
    if (decision === "APPROVE") {
      body.accepted_proposal_ids = Array.from(selectedProposalIds);
    } else if (decision === "REVISE" && reviseBrief.trim()) {
      body.brief = reviseBrief.trim();
    }
    const response = await apiFetch(`/api/jobs/${job.id}/campaigns/${campaign.id}/decision`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    setDeciding(null);
    if (response.status === 401) return window.location.replace("/login");
    if (!response.ok) {
      let code: string | null = null;
      try {
        const errBody = (await response.json()) as { detail?: { code?: unknown } };
        if (typeof errBody?.detail?.code === "string") code = errBody.detail.code;
      } catch {
        code = null;
      }
      setDecisionError({ status: response.status, code });
      if (response.status === 409) setVersion((v) => v + 1);
      return;
    }
    const updated = (await response.json()) as CampaignDetail;
    setCampaign(updated);
    setHistoryVersion((v) => v + 1);
    onActivity?.();
    if (decision === "APPROVE") {
      onJobUpdated?.();
    }
  }

  function onReviseSubmit(event: FormEvent) {
    event.preventDefault();
    void submitDecision("REVISE");
  }

  function formatUsd(value: number): string {
    return value.toLocaleString(locale, {
      minimumFractionDigits: 2,
      maximumFractionDigits: 4,
    });
  }

  function describeEvent(ev: CampaignEvent): string {
    const tool = knownCampaignTool(ev.payload.tool);
    const toolLabel = tool
      ? t(`tool.${tool}`)
      : typeof ev.payload.tool === "string"
        ? ev.payload.tool
        : null;
    if (ev.type === "PLAN") {
      const rationale = typeof ev.payload.rationale === "string" ? ev.payload.rationale : "";
      const steps = Array.isArray(ev.payload.steps)
        ? ev.payload.steps
            .map((s) => {
              const name = knownCampaignTool((s as { tool?: unknown })?.tool);
              return name ? t(`tool.${name}`) : String((s as { tool?: unknown })?.tool ?? "");
            })
            .filter(Boolean)
            .join(" → ")
        : "";
      return [rationale, steps].filter(Boolean).join(" — ");
    }
    if (ev.type === "TOOL_CALL") {
      const reason = typeof ev.payload.reason === "string" ? ev.payload.reason : "";
      return [toolLabel, reason].filter(Boolean).join(": ");
    }
    if (ev.type === "TOOL_RESULT") {
      const statusKey = knownToolStatus(ev.payload.status);
      const resultStatus = statusKey ? t(`toolStatus.${statusKey}`) : "";
      return [toolLabel, resultStatus].filter(Boolean).join(" · ");
    }
    if (ev.type === "REFLECTION") {
      const decisionKey = knownReflectionDecision(ev.payload.decision);
      const decision = decisionKey ? t(`reflectionDecision.${decisionKey}`) : "";
      const qualified = ev.payload.qualified_count;
      const target = ev.payload.target_count;
      const ratio =
        typeof qualified === "number" && typeof target === "number" ? `${qualified}/${target}` : "";
      return [decision, ratio].filter(Boolean).join(" · ");
    }
    if (ev.type === "CHECKPOINT") {
      const escalationText = formatEscalation(ev.payload);
      return escalationText ?? t("checkpointTitle");
    }
    if (ev.type === "DECISION") {
      if (ev.payload.reason === "CHECKPOINT_EXPIRED") {
        return t("decisionEvent.EXPIRED", { days: Number(ev.payload.expired_after_days ?? 14) });
      }
      const kind = ev.payload.decision;
      if (kind === "APPROVE") {
        return t("decisionEvent.APPROVE", {
          shortlisted: Number(ev.payload.shortlisted_count ?? 0),
          rediscovery: Number(ev.payload.rediscovery_added_count ?? 0),
        });
      }
      if (kind === "REVISE") {
        return t("decisionEvent.REVISE", { revision: Number(ev.payload.revision_count ?? 1) });
      }
      if (kind === "REJECT") {
        return t("decisionEvent.REJECT");
      }
      return "";
    }
    if (ev.type === "ERROR") {
      const code = typeof ev.payload.error_code === "string" ? ev.payload.error_code : null;
      const known = knownCampaignErrorCode(code);
      return known ? t(`errorCode.${known}`) : t("errorCodeFallback", { code: code ?? "ERROR" });
    }
    return "";
  }

  function formatEscalation(payload: Record<string, unknown> | null): string | null {
    if (!payload) return campaign?.escalation_reason ?? null;
    const code = knownEscalationCode(payload.escalation_code);
    if (code) {
      return t(`escalationCode.${code}`, {
        qualified: Number(payload.qualified_count ?? 0),
        rediscovery: Number(payload.rediscovery_qualified_count ?? 0),
        totalQualified:
          Number(payload.qualified_count ?? 0) + Number(payload.rediscovery_qualified_count ?? 0),
        target: Number(payload.target_count ?? campaign?.target_count ?? 0),
        rounds: Number(payload.reflection_count ?? campaign?.reflection_count ?? 0),
      });
    }
    return typeof payload.escalation_reason === "string" && payload.escalation_reason
      ? payload.escalation_reason
      : (campaign?.escalation_reason ?? null);
  }

  const latestCheckpointEvent = campaign?.events.findLast((ev) => ev.type === "CHECKPOINT") ?? null;
  const escalationMessage = campaign?.escalation_reason
    ? formatEscalation(latestCheckpointEvent?.payload ?? null)
    : null;
  const errorCodeKey = knownCampaignErrorCode(campaign?.error_code ?? null);

  return (
    <section className="flex flex-col gap-4 border-t border-hairline-cloud pt-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-3">
          <h2 className="heading-display text-2xl font-semibold">{t("title")}</h2>
          {campaign && <Badge>{t(`status.${campaign.status}`)}</Badge>}
        </div>
        {campaign && (
          <div className="flex flex-wrap items-center gap-4 font-mono text-xs text-ink-deep">
            <span>{t("targetSummary", { count: campaign.target_count })}</span>
            <span>
              {t("costSummary", {
                spent: formatUsd(campaign.total_cost_usd),
                cap: formatUsd(campaign.cost_cap_usd),
              })}
            </span>
          </div>
        )}
      </div>

      <p className="text-sm">{t("description")}</p>

      {job.status === "ARCHIVED" && !active && (
        <p className="text-sm font-medium">{t("archivedNote")}</p>
      )}

      {/* Create Campaign form: visible only to Recruiter / Company Admin when Job is editable and no active Campaign exists. */}
      {editable && !active && !viewingHistory && (
        <form
          onSubmit={onStart}
          className="flex flex-col gap-3 rounded-xl border border-hairline-cloud bg-surface-canvas-light p-5"
        >
          <label className="flex flex-col gap-1 text-sm font-medium">
            {t("briefLabel")}
            <textarea
              required
              rows={3}
              maxLength={4000}
              value={brief}
              onChange={(e) => setBrief(e.target.value)}
              placeholder={t("briefPlaceholder")}
              className="text-input"
            />
          </label>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="flex flex-col gap-1 text-sm font-medium">
              {t("targetLabel")}
              <input
                type="number"
                min={CAMPAIGN_TARGET_MIN}
                max={CAMPAIGN_TARGET_MAX}
                value={targetInput}
                onChange={(e) => setTargetInput(e.target.value)}
                className="text-input font-mono"
              />
            </label>
            <label className="flex flex-col gap-1 text-sm font-medium">
              {t("costCapLabel")}
              <input
                type="number"
                step="0.10"
                min="0.01"
                max={CAMPAIGN_COST_CAP_MAX}
                value={costCapInput}
                onChange={(e) => setCostCapInput(e.target.value)}
                className="text-input font-mono"
              />
            </label>
          </div>
          {startError !== null && (
            <p role="alert" className="text-sm font-medium">
              {t(`startError.${campaignStartError(startError)}`)}
            </p>
          )}
          <button
            type="submit"
            disabled={starting || !brief.trim()}
            className="button-outline self-start"
          >
            {starting ? t("starting") : campaign ? t("startNew") : t("start")}
          </button>
        </form>
      )}

      {!campaign && !editable && <p className="text-sm">{t("empty")}</p>}

      {campaign && (
        <div className="flex flex-col gap-4 rounded-xl border border-hairline-cloud p-5">
          {viewingHistory && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-hairline-cloud bg-surface-canvas-light p-3 text-sm text-ink-deep">
              <span>{t("historyViewingBanner")}</span>
              <button
                type="button"
                onClick={() => setSelectedHistoryId(null)}
                className="button-outline"
              >
                {t("historyBackToLatest")}
              </button>
            </div>
          )}

          {/* Live phase progress stepper + Cancel button */}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <ol
              aria-label={t("progressLabel")}
              className="flex flex-wrap items-center gap-2 text-xs font-semibold tracking-[0.2px] uppercase"
            >
              {CAMPAIGN_PHASES.map((phase, idx) => {
                const isCurrent = phaseIdx === idx;
                const isDone = phaseIdx > idx || campaign.status === "APPROVED";
                return (
                  <li
                    key={phase}
                    aria-current={isCurrent ? "step" : undefined}
                    className={
                      isCurrent
                        ? "rounded-xs bg-primary px-2.5 py-1 text-on-primary"
                        : isDone
                          ? "rounded-xs bg-surface-night px-2.5 py-1 text-on-primary"
                          : "rounded-xs border border-hairline-cloud px-2.5 py-1 text-accent-violet-mid"
                    }
                  >
                    {t(`phase.${phase}`)}
                  </li>
                );
              })}
            </ol>

            {editable && active && !viewingHistory && (
              <button
                type="button"
                disabled={cancelling}
                onClick={onCancel}
                className="button-outline"
              >
                {cancelling ? t("cancelling") : t("cancel")}
              </button>
            )}
          </div>

          {cancelError !== null && (
            <p role="alert" className="text-sm font-medium">
              {t(`cancelError.${campaignCancelError(cancelError)}`)}
            </p>
          )}

          <p className="rounded-md border border-hairline-cloud p-3 text-sm">{campaign.brief}</p>

          {running && (
            <p role="status" className="font-mono text-xs tracking-[0.2px] uppercase">
              {t(`status.${campaign.status}`)}…
            </p>
          )}

          {campaign.status === "APPROVED" && (
            <p role="status" className="rounded-lg border border-hairline-cloud p-3 text-sm">
              {t("approvedBanner")}
            </p>
          )}

          {campaign.status === "REJECTED" && (
            <p role="status" className="rounded-lg border border-hairline-cloud p-3 text-sm">
              {isExpiredCheckpoint(campaign) ? t("expiredBanner") : t("rejectedBanner")}
            </p>
          )}

          {campaign.status === "CANCELLED" && (
            <p role="status" className="rounded-lg border border-hairline-cloud p-3 text-sm">
              {t("cancelledBanner")}
            </p>
          )}

          {campaign.status === "FAILED" && (
            <p
              role="alert"
              className="rounded-lg border border-hairline-violet bg-surface-night p-4 text-sm text-on-primary"
            >
              {t("failedBanner", {
                reason: errorCodeKey
                  ? t(`errorCode.${errorCodeKey}`)
                  : t("errorCodeFallback", { code: campaign.error_code ?? "FAILED" }),
              })}
            </p>
          )}

          {/* Checkpoint & Decided Proposals view: light transactional surface matching Job page canvas (DESIGN.md) */}
          {showProposals && (
            <div className="flex flex-col gap-4 rounded-xl border border-hairline-cloud bg-surface-canvas-light p-5 text-ink-deep">
              {campaign.status === "AWAITING_DECISION" && (
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="flex flex-col gap-1">
                    <h3 className="heading-display text-xl font-semibold">
                      {t("checkpointTitle")}
                    </h3>
                    <p className="text-sm">{t("checkpointNote")}</p>
                  </div>
                  <span className="font-mono text-xs text-ink-deep">
                    {t("revisionSummary", {
                      used: campaign.revision_count,
                      max: CAMPAIGN_MAX_REVISE_ROUNDS,
                    })}
                  </span>
                </div>
              )}

              {job.status === "ARCHIVED" && campaign.status === "AWAITING_DECISION" && (
                <p
                  role="status"
                  className="rounded-lg border border-hairline-cloud p-3 text-sm font-medium"
                >
                  {t("decisionArchivedNote")}
                </p>
              )}

              {escalationMessage && (
                <div
                  role="alert"
                  className="flex flex-col gap-1 rounded-lg border border-hairline-violet bg-surface-night p-4 text-on-primary"
                >
                  <p className="text-xs font-bold tracking-[0.25px] text-accent-pink uppercase">
                    {t("escalationTitle")}
                  </p>
                  <p className="text-sm text-on-primary">{escalationMessage}</p>
                </div>
              )}

              <div className="flex flex-col gap-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h4 className="text-sm font-semibold tracking-[0.2px] uppercase">
                    {t("shortlistTitle", { count: shortlistProposals.length })}
                  </h4>
                  {canDecide && selectableTotal > 0 && (
                    <span className="font-mono text-xs">
                      {t("selectedSummary", {
                        selected: selectedProposalIds.size,
                        total: selectableTotal,
                      })}
                    </span>
                  )}
                </div>
                {shortlistProposals.length === 0 ? (
                  <p className="text-sm">{t("shortlistEmpty")}</p>
                ) : (
                  <ol className="flex flex-col gap-3">
                    {shortlistProposals.map((proposal) => (
                      <ProposalCard
                        key={proposal.id}
                        proposal={proposal}
                        locale={locale}
                        selectable={canDecide}
                        checked={selectedProposalIds.has(proposal.id)}
                        onToggle={() =>
                          setSelectedProposalIds((prev) => toggleProposalId(prev, proposal.id))
                        }
                        stageLabel={(stage) => {
                          try {
                            return stageName(stage as Parameters<typeof stageName>[0]);
                          } catch {
                            return stage;
                          }
                        }}
                      />
                    ))}
                  </ol>
                )}
              </div>

              {rediscoveryProposals.length > 0 && (
                <div className="flex flex-col gap-3 border-t border-hairline-cloud pt-4">
                  <div className="flex flex-col gap-1">
                    <h4 className="text-sm font-semibold tracking-[0.2px] uppercase">
                      {t("rediscoveryTitle", { count: rediscoveryProposals.length })}
                    </h4>
                    <p className="text-sm">{t("rediscoveryNote")}</p>
                  </div>
                  <ol className="flex flex-col gap-3">
                    {rediscoveryProposals.map((proposal) => (
                      <RediscoveryProposalCard
                        key={proposal.id}
                        proposal={proposal}
                        locale={locale}
                        selectable={canDecide}
                        checked={selectedProposalIds.has(proposal.id)}
                        onToggle={() =>
                          setSelectedProposalIds((prev) => toggleProposalId(prev, proposal.id))
                        }
                      />
                    ))}
                  </ol>
                </div>
              )}

              {whatIfProposals.length > 0 && (
                <div className="flex flex-col gap-3 border-t border-hairline-cloud pt-4">
                  <div className="flex flex-col gap-1">
                    <h4 className="text-sm font-semibold tracking-[0.2px] uppercase">
                      {t("whatIfTitle", { count: whatIfProposals.length })}
                    </h4>
                    <p className="text-sm">{t("whatIfNote")}</p>
                  </div>
                  <ul className="grid gap-3 sm:grid-cols-2">
                    {whatIfProposals.map((proposal) => (
                      <WhatIfProposalCard key={proposal.id} proposal={proposal} locale={locale} />
                    ))}
                  </ul>
                </div>
              )}

              {/* Recruiter Decision controls: hidden for Reviewer and locked on ARCHIVED Jobs */}
              {canDecide && (
                <div className="flex flex-col gap-4 border-t border-hairline-cloud pt-4">
                  <h4 className="text-sm font-semibold tracking-[0.2px] uppercase">
                    {t("decisionTitle")}
                  </h4>

                  {decisionError !== null && (
                    <p role="alert" className="text-sm font-medium">
                      {t(
                        `decisionError.${campaignDecisionError(decisionError.status, decisionError.code)}`,
                      )}
                    </p>
                  )}

                  <div className="flex flex-wrap items-center gap-3">
                    <button
                      type="button"
                      disabled={deciding !== null}
                      onClick={() => void submitDecision("APPROVE")}
                      className="button-outline"
                    >
                      {deciding === "APPROVE"
                        ? t("approving")
                        : selectableTotal > 0
                          ? t("approve", { count: selectedProposalIds.size })
                          : t("approveNone")}
                    </button>
                    <button
                      type="button"
                      disabled={deciding !== null}
                      onClick={() => void submitDecision("REJECT")}
                      className="button-outline"
                    >
                      {deciding === "REJECT" ? t("rejecting") : t("reject")}
                    </button>
                  </div>

                  <form
                    onSubmit={onReviseSubmit}
                    className="flex flex-col gap-3 rounded-lg border border-hairline-cloud p-4"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label
                        htmlFor={`revise-brief-${campaign.id}`}
                        className="text-sm font-medium"
                      >
                        {t("reviseBriefLabel")}
                      </label>
                      <span className="font-mono text-xs">
                        {t("revisionSummary", {
                          used: campaign.revision_count,
                          max: CAMPAIGN_MAX_REVISE_ROUNDS,
                        })}
                      </span>
                    </div>
                    <textarea
                      id={`revise-brief-${campaign.id}`}
                      rows={3}
                      maxLength={4000}
                      disabled={!reviseAllowed || deciding !== null}
                      value={reviseBrief}
                      onChange={(e) => setReviseBrief(e.target.value)}
                      placeholder={t("reviseBriefPlaceholder")}
                      className="text-input"
                    />
                    {!reviseAllowed && (
                      <p role="status" className="text-sm font-medium">
                        {t("maxRevisionsReached", { max: CAMPAIGN_MAX_REVISE_ROUNDS })}
                      </p>
                    )}
                    <button
                      type="submit"
                      disabled={!reviseAllowed || deciding !== null}
                      className="button-outline self-start"
                    >
                      {deciding === "REVISE" ? t("revising") : t("revise")}
                    </button>
                  </form>
                </div>
              )}
            </div>
          )}

          {/* Reasoning & tool execution log (campaign_events) */}
          <div className="flex flex-col gap-2 border-t border-hairline-cloud pt-4">
            <h3 className="text-sm font-semibold tracking-[0.2px] uppercase">{t("logTitle")}</h3>
            {campaign.events.length === 0 ? (
              <p className="text-sm">{t("logEmpty")}</p>
            ) : (
              <ol className="flex flex-col gap-2">
                {campaign.events.map((ev) => (
                  <li
                    key={ev.id}
                    className="flex flex-wrap items-baseline justify-between gap-2 border-b border-hairline-cloud pb-2 text-sm"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-xs">#{ev.seq}</span>
                      <Badge>{t(`eventType.${ev.type}`)}</Badge>
                      <span>{describeEvent(ev)}</span>
                    </div>
                    <time dateTime={ev.created_at} className="font-mono text-xs">
                      {new Date(ev.created_at).toLocaleString(locale)}
                    </time>
                  </li>
                ))}
              </ol>
            )}
          </div>
        </div>
      )}

      {/* Finished Campaigns history list */}
      {finishedHistory.length > 0 && (
        <div className="flex flex-col gap-3 rounded-xl border border-hairline-cloud p-5">
          <h3 className="text-sm font-semibold tracking-[0.2px] uppercase">
            {t("historyTitle", { count: finishedHistory.length })}
          </h3>
          <ol className="flex flex-col gap-2">
            {finishedHistory.map((item) => {
              const isCurrent = campaign?.id === item.id;
              return (
                <li
                  key={item.id}
                  className="flex flex-wrap items-center justify-between gap-3 border-b border-hairline-cloud pb-2 text-sm last:border-b-0 last:pb-0"
                >
                  <div className="flex min-w-0 flex-1 flex-col gap-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge>{t(`status.${item.status}`)}</Badge>
                      <span className="font-mono text-xs">
                        {t("targetSummary", { count: item.target_count })}
                      </span>
                      <span className="font-mono text-xs">
                        {t("historyRevisions", { count: item.revision_count })}
                      </span>
                      <span className="font-mono text-xs">
                        {t("costSummary", {
                          spent: formatUsd(item.total_cost_usd),
                          cap: formatUsd(item.cost_cap_usd),
                        })}
                      </span>
                      <time
                        dateTime={item.finished_at ?? item.updated_at}
                        className="font-mono text-xs"
                      >
                        {new Date(item.finished_at ?? item.updated_at).toLocaleString(locale)}
                      </time>
                    </div>
                    <p className="truncate text-sm">{item.brief}</p>
                  </div>
                  <button
                    type="button"
                    disabled={isCurrent}
                    onClick={() => setSelectedHistoryId(item.id)}
                    className="button-outline"
                  >
                    {isCurrent ? t("historyViewing") : t("historyView")}
                  </button>
                </li>
              );
            })}
          </ol>
        </div>
      )}
    </section>
  );
}

function ProposalHeaderLeft({
  displayName,
  rank,
  qualified,
  accepted,
  selectable,
  checked,
  onToggle,
  stageBadge,
}: {
  displayName: string;
  rank: number;
  qualified: boolean;
  accepted: boolean | null;
  selectable: boolean;
  checked: boolean;
  onToggle: () => void;
  stageBadge?: string;
}) {
  const t = useTranslations("campaign");
  return (
    <div className="flex flex-wrap items-center gap-2">
      {selectable && (
        <input
          type="checkbox"
          aria-label={t("selectProposal", { name: displayName })}
          checked={checked}
          onChange={onToggle}
        />
      )}
      <span className="font-mono text-sm font-bold">#{rank}</span>
      <span className="font-semibold">{displayName}</span>
      {stageBadge && <Badge>{stageBadge}</Badge>}
      {qualified ? (
        <Badge>{t("qualifiedBadge")}</Badge>
      ) : (
        <span className="rounded-xs border border-hairline-cloud px-2 py-0.5 text-[10px]/[1.8] font-semibold tracking-[0.25px] text-accent-violet-mid uppercase">
          {t("notQualifiedBadge")}
        </span>
      )}
      {accepted === true && <Badge>{t("proposalAccepted")}</Badge>}
      {accepted === false && (
        <span className="rounded-xs border border-hairline-cloud px-2 py-0.5 text-[10px]/[1.8] font-semibold tracking-[0.25px] text-accent-violet-mid uppercase">
          {t("proposalDeclined")}
        </span>
      )}
    </div>
  );
}

function ProposalCard({
  proposal,
  locale,
  selectable,
  checked,
  onToggle,
  stageLabel,
}: {
  proposal: CampaignProposal;
  locale: string;
  selectable: boolean;
  checked: boolean;
  onToggle: () => void;
  stageLabel: (stage: string) => string;
}) {
  const t = useTranslations("campaign");
  const s = proposal.shortlist;
  if (!s) return null;

  const displayName = s.full_name ?? t("unnamed");
  const fmt = (value: number | null) =>
    value === null ? "—" : value.toLocaleString(locale, { maximumFractionDigits: 2 });
  const coveragePct =
    s.must_have_coverage === null
      ? "—"
      : `${Math.round(s.must_have_coverage * 100).toLocaleString(locale)}%`;

  return (
    <li className="flex flex-col gap-3 rounded-xl border border-hairline-cloud bg-surface-canvas-light p-4 text-ink-deep">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <ProposalHeaderLeft
          displayName={displayName}
          rank={s.rank}
          qualified={s.qualified}
          accepted={proposal.accepted}
          selectable={selectable}
          checked={checked}
          onToggle={onToggle}
          stageBadge={stageLabel(s.stage)}
        />
        {s.anomalies.length > 0 && (
          <span className="rounded-xs border border-accent-pink px-2 py-0.5 text-[10px]/[1.8] font-semibold tracking-[0.25px] text-ink-deep uppercase">
            {t("anomaliesWarning", { count: s.anomalies.length })}
          </span>
        )}
      </div>

      {/* Contact fields appear only when returned by API (Recruiter / Company Admin, never Reviewer). */}
      {(s.email || s.phone) && (
        <p className="font-mono text-xs">{[s.email, s.phone].filter(Boolean).join(" · ")}</p>
      )}

      <dl className="grid grid-cols-2 gap-3 rounded-lg border border-hairline-cloud p-3 sm:grid-cols-5">
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreTotal")}
          </dt>
          <dd className="font-mono text-lg font-bold">{fmt(s.total_score)}</dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreTechnical")}
          </dt>
          <dd className="font-mono text-base font-semibold">{fmt(s.technical_score)}</dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreSoftSkills")}
          </dt>
          <dd className="font-mono text-base font-semibold">{fmt(s.soft_skills_score)}</dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreExperience")}
          </dt>
          <dd className="font-mono text-base font-semibold">{fmt(s.experience_score)}</dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreCoverage")}
          </dt>
          <dd className="font-mono text-base font-semibold">{coveragePct}</dd>
        </div>
      </dl>

      {s.anomalies.length > 0 && (
        <ul className="flex flex-wrap gap-2">
          {s.anomalies.map((anomaly, idx) => (
            <li key={idx} className="rounded-xs border border-accent-pink px-2 py-1 text-xs">
              {anomaly}
            </li>
          ))}
        </ul>
      )}

      <details className="flex flex-col gap-3 border-t border-hairline-cloud pt-3">
        <summary className="cursor-pointer text-sm font-medium underline">
          {t("viewReportAndQuestions")}
        </summary>
        <div className="mt-3 flex flex-col gap-4">
          <ScoreBreakdown score={s} />
          <InterviewQuestionsSection
            name={s.full_name ?? t("unnamed")}
            questionSet={s.interview_questions}
            generating={false}
            retrying={false}
          />
        </div>
      </details>
    </li>
  );
}

function RediscoveryProposalCard({
  proposal,
  locale,
  selectable,
  checked,
  onToggle,
}: {
  proposal: CampaignProposal;
  locale: string;
  selectable: boolean;
  checked: boolean;
  onToggle: () => void;
}) {
  const t = useTranslations("campaign");
  const r = proposal.rediscovery;
  if (!r) return null;

  const displayName = r.full_name ?? t("unnamed");
  const fmt = (value: number | null) =>
    value === null ? "—" : value.toLocaleString(locale, { maximumFractionDigits: 2 });
  const similarityPct = `${Math.round(r.similarity * 100).toLocaleString(locale)}%`;
  const coveragePct =
    r.must_have_coverage === null
      ? "—"
      : `${Math.round(r.must_have_coverage * 100).toLocaleString(locale)}%`;

  return (
    <li className="flex flex-col gap-3 rounded-xl border border-hairline-cloud bg-surface-canvas-light p-4 text-ink-deep">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <ProposalHeaderLeft
          displayName={displayName}
          rank={r.rank}
          qualified={r.qualified}
          accepted={proposal.accepted}
          selectable={selectable}
          checked={checked}
          onToggle={onToggle}
        />
        {r.anomalies.length > 0 && (
          <span className="rounded-xs border border-accent-pink px-2 py-0.5 text-[10px]/[1.8] font-semibold tracking-[0.25px] text-ink-deep uppercase">
            {t("anomaliesWarning", { count: r.anomalies.length })}
          </span>
        )}
      </div>

      {/* Contact fields appear only when returned by API (Recruiter / Company Admin, never Reviewer). */}
      {(r.email || r.phone) && (
        <p className="font-mono text-xs">{[r.email, r.phone].filter(Boolean).join(" · ")}</p>
      )}

      <dl className="grid grid-cols-2 gap-3 rounded-lg border border-hairline-cloud p-3 sm:grid-cols-6">
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreSimilarity")}
          </dt>
          <dd className="font-mono text-base font-bold">{similarityPct}</dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreTotal")}
          </dt>
          <dd className="font-mono text-lg font-bold">{fmt(r.total_score)}</dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreTechnical")}
          </dt>
          <dd className="font-mono text-base font-semibold">{fmt(r.technical_score)}</dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreSoftSkills")}
          </dt>
          <dd className="font-mono text-base font-semibold">{fmt(r.soft_skills_score)}</dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreExperience")}
          </dt>
          <dd className="font-mono text-base font-semibold">{fmt(r.experience_score)}</dd>
        </div>
        <div>
          <dt className="text-[10px] font-semibold tracking-[0.25px] uppercase">
            {t("scoreCoverage")}
          </dt>
          <dd className="font-mono text-base font-semibold">{coveragePct}</dd>
        </div>
      </dl>

      {r.anomalies.length > 0 && (
        <ul className="flex flex-wrap gap-2">
          {r.anomalies.map((anomaly, idx) => (
            <li key={idx} className="rounded-xs border border-accent-pink px-2 py-1 text-xs">
              {anomaly}
            </li>
          ))}
        </ul>
      )}

      <details className="flex flex-col gap-3 border-t border-hairline-cloud pt-3">
        <summary className="cursor-pointer text-sm font-medium underline">
          {t("viewFitGapReport")}
        </summary>
        <div className="mt-3 flex flex-col gap-4">
          <ScoreBreakdown score={r} />
        </div>
      </details>
    </li>
  );
}

function WhatIfProposalCard({ proposal, locale }: { proposal: CampaignProposal; locale: string }) {
  const t = useTranslations("campaign");
  const w = proposal.what_if;
  if (!w) return null;

  const fmtWeights = (wt: { technical: number; soft_skills: number; experience: number }) =>
    `${wt.technical.toLocaleString(locale)}% / ${wt.soft_skills.toLocaleString(locale)}% / ${wt.experience.toLocaleString(locale)}%`;

  return (
    <li className="flex flex-col justify-between gap-3 rounded-xl border border-hairline-cloud bg-surface-canvas-light p-4 text-ink-deep">
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Badge>{w.kind === "MUST_HAVE" ? t("whatIfKindMustHave") : t("whatIfKindWeights")}</Badge>
          <Badge>{t("whatIfGainBadge", { gain: w.gain.toLocaleString(locale) })}</Badge>
        </div>

        {w.kind === "MUST_HAVE" && w.demoted_skills.length > 0 && (
          <div className="flex flex-col gap-1.5 text-sm">
            <span className="font-medium">{t("whatIfDemoteLabel")}</span>
            <ul className="flex flex-wrap gap-1.5">
              {w.demoted_skills.map((skill) => (
                <li
                  key={skill}
                  className="rounded-xs border border-hairline-cloud px-2 py-0.5 font-mono text-xs font-semibold"
                >
                  {skill}
                </li>
              ))}
            </ul>
          </div>
        )}

        {w.kind === "WEIGHTS" && w.weights && (
          <div className="flex flex-col gap-1 text-sm">
            <span className="font-medium">{t("whatIfWeightsLabel")}</span>
            <p className="font-mono text-xs font-semibold">
              {w.weights_before
                ? `${fmtWeights(w.weights_before)} → ${fmtWeights(w.weights)}`
                : fmtWeights(w.weights)}
            </p>
          </div>
        )}
      </div>

      <p className="border-t border-hairline-cloud pt-2 font-mono text-xs font-semibold">
        {t("whatIfQualifiedChange", {
          before: w.qualified_before.toLocaleString(locale),
          after: w.qualified_after.toLocaleString(locale),
        })}
      </p>
    </li>
  );
}
