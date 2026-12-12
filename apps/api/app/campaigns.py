"""Smart Recruitment Agent — Campaign Orchestrator (FR-A0, ADR-0004, SAD §5.3, ERD §5).

Production FastAPI + Celery adapter over the shared LangGraph `StateGraph` in
`smart_ats_scoring.campaign_agent`:
- Durable PostgreSQL checkpoints (`PostgresSaver`, `thread_id = campaign_id`) containing only IDs
  and summaries (zero CV text or candidate PII).
- Hard code-level capability check: before a Recruiter Decision, Agent tools ONLY read or create
  derived data (parsed JD without confirming, parsed CV documents, AGENT Scoring Runs, Talent
  Rediscovery scores in `rediscovery_scores`, deterministic What-if Suggestions, draft shortlist
  proposals, STAR interview questions). ATS recruitment mutations (criteria confirmation, Stage
  changes to `SHORTLISTED`, Application creation from Rediscovery) execute ONLY after an explicit
  Recruiter `APPROVE` Decision, in one transaction under `actor_type = 'USER'`.
- Guardrails on every step: cancellation, per-campaign `cost_cap_usd`, Tenant monthly AI Budget,
  per-turn machine time budget (NFR-PERF-05), and beat stuck-row sweep (SAD §6).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from celery.exceptions import TaskPredicate
from fastapi import APIRouter, HTTPException, status
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app import ai, audit, events, outbox, rediscovery, scoring_runs, storage, usage
from app.db import tenant_session
from app.jobs import MANAGERS, Criteria, JobReader, JobWriter, LockedJob
from app.worker import tenant_task
from smart_ats_scoring import parsing
from smart_ats_scoring.campaign_agent import (
    EXECUTABLE_ACT_TOOLS,
    REDISCOVERY_MIN_SIMILARITY,
    CampaignDecisionType,
    CampaignEventType,
    CampaignPhase,
    CampaignState,
    GuardrailFeature,
    PlanOutcome,
    ToolOutcome,
    build_campaign_graph,
    initial_campaign_state,
    serialize_what_if_suggestions,
)
from smart_ats_scoring.campaign_agent import (
    MAX_REFLECT_ROUNDS as MAX_REFLECT_ROUNDS,
)
from smart_ats_scoring.campaign_agent import (
    MAX_REVISE_ROUNDS as MAX_REVISE_ROUNDS,
)
from smart_ats_scoring.embedding import (
    embed_text,
    embedder_from_env,
    job_embedding_text,
    threshold,
)
from smart_ats_scoring.extraction import ExtractionError, extract_text
from smart_ats_scoring.interview_questions import (
    INTERVIEW_QUESTIONS_PROMPT_VERSION,
)
from smart_ats_scoring.interview_questions import (
    generate_interview_questions as generate_questions,
)
from smart_ats_scoring.llm import UnusableResponse, is_transient_error, llm_from_env
from smart_ats_scoring.pricing import cost as usage_cost
from smart_ats_scoring.scoring import PROMPT_VERSION, RUBRIC_VERSION, Weights
from smart_ats_scoring.whatif import ScoredApplication, is_qualified, simulate_criteria_change

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/jobs", tags=["campaigns"])

# FR-A0 defaults and bounds.
DEFAULT_TARGET_COUNT = 5
MIN_TARGET_COUNT = 1
MAX_TARGET_COUNT = 50
DEFAULT_COST_CAP_USD = Decimal("2.00")
MAX_COST_CAP_USD = Decimal("1000.00")
# NFR-PERF-05: <= 15 minutes of machine time per turn (excluding Checkpoint wait time).
MAX_TURN_SECONDS = 15 * 60.0
# FR-A0: Checkpoints without a Recruiter Decision expire automatically after 14 days.
CHECKPOINT_TTL = timedelta(days=14)
MAX_CAMPAIGN_HISTORY = 50

_EXECUTABLE_ACT_TOOLS = EXECUTABLE_ACT_TOOLS

CampaignStatus = Literal[
    "PLANNING",
    "EXECUTING",
    "REFLECTING",
    "AWAITING_DECISION",
    "APPROVED",
    "REJECTED",
    "FAILED",
    "CANCELLED",
]
ProposalKind = Literal["SHORTLIST", "REDISCOVERY", "WHAT_IF"]

ACTIVE_STATUSES: tuple[CampaignStatus, ...] = (
    "PLANNING",
    "EXECUTING",
    "REFLECTING",
    "AWAITING_DECISION",
)
RUNNING_STATUSES: tuple[CampaignStatus, ...] = ("PLANNING", "EXECUTING", "REFLECTING")


# ---------------------------------------------------------------------------
# API schemas
# ---------------------------------------------------------------------------


class CreateCampaignRequest(BaseModel):
    brief: str = Field(min_length=1, max_length=4000)
    target_count: int = Field(
        default=DEFAULT_TARGET_COUNT, ge=MIN_TARGET_COUNT, le=MAX_TARGET_COUNT
    )
    cost_cap_usd: Decimal = Field(default=DEFAULT_COST_CAP_USD, gt=0, le=MAX_COST_CAP_USD)

    @field_validator("brief")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Campaign Brief must not be empty")
        return cleaned


class CampaignCreated(BaseModel):
    id: uuid.UUID
    status: CampaignStatus


class CampaignDecisionRequest(BaseModel):
    decision: CampaignDecisionType
    accepted_proposal_ids: list[uuid.UUID] | None = None
    brief: str | None = Field(default=None, max_length=4000)

    @field_validator("brief")
    @classmethod
    def _clean_brief(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Campaign Brief must not be empty")
        return cleaned

    @field_validator("accepted_proposal_ids")
    @classmethod
    def _unique_proposal_ids(cls, value: list[uuid.UUID] | None) -> list[uuid.UUID] | None:
        if value is None:
            return None
        if len(set(value)) != len(value):
            raise ValueError("Duplicate proposal IDs are not allowed")
        return value


class _DecisionError(Exception):
    """Domain validation/conflict error raised inside a decision transaction."""

    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


class CampaignEventOut(BaseModel):
    id: uuid.UUID
    seq: int
    type: CampaignEventType
    payload: dict[str, Any]
    created_at: datetime


class ShortlistProposalDetails(BaseModel):
    """Enriched Shortlist proposal for Reviewer (no email/phone, SRS §2.1)."""

    application_id: uuid.UUID
    candidate_id: uuid.UUID
    full_name: str | None
    stage: str
    rank: int
    qualified: bool
    scoring_run_id: uuid.UUID | None = None
    technical_score: float | None = None
    soft_skills_score: float | None = None
    experience_score: float | None = None
    total_score: float | None = None
    must_have_coverage: float | None = None
    must_have_detail: dict[str, Any] | None = None
    experience_detail: dict[str, Any] | None = None
    rubric_grades: dict[str, Any] | None = None
    fit_gap_report: dict[str, Any] | None = None
    grounding_rate: float | None = None
    anomalies: list[str] = []
    interview_questions: scoring_runs.InterviewQuestionSetOut | None = None


class ShortlistProposalDetailsWithContact(ShortlistProposalDetails):
    """Enriched Shortlist proposal for Recruiter and Company Admin."""

    email: str | None = None
    phone: str | None = None


class RediscoveryProposalDetails(BaseModel):
    """Enriched Talent Rediscovery proposal for Reviewer (no email/phone, SRS §2.1)."""

    candidate_id: uuid.UUID
    cv_document_id: uuid.UUID | None = None
    full_name: str | None
    file_name: str | None = None
    rank: int
    similarity: float
    qualified: bool
    technical_score: float | None = None
    soft_skills_score: float | None = None
    experience_score: float | None = None
    total_score: float | None = None
    must_have_coverage: float | None = None
    must_have_detail: dict[str, Any] | None = None
    experience_detail: dict[str, Any] | None = None
    rubric_grades: dict[str, Any] | None = None
    fit_gap_report: dict[str, Any] | None = None
    grounding_rate: float | None = None
    anomalies: list[str] = []


class RediscoveryProposalDetailsWithContact(RediscoveryProposalDetails):
    """Enriched Talent Rediscovery proposal for Recruiter and Company Admin."""

    email: str | None = None
    phone: str | None = None


class WhatIfWeights(BaseModel):
    technical: int
    soft_skills: int
    experience: int


class WhatIfProposalDetails(BaseModel):
    """Enriched deterministic What-if Suggestion proposal (FR-A0, FR-A1.3)."""

    rank: int
    kind: Literal["MUST_HAVE", "WEIGHTS"]
    demoted_skills: list[str] = []
    weights_before: WhatIfWeights | None = None
    weights: WhatIfWeights | None = None
    qualified_before: int
    qualified_after: int
    gain: int
    newly_qualified_application_ids: list[uuid.UUID] = []


class CampaignProposalOut(BaseModel):
    id: uuid.UUID
    kind: ProposalKind
    application_id: uuid.UUID | None
    candidate_id: uuid.UUID | None
    payload: dict[str, Any]
    accepted: bool | None
    created_at: datetime
    shortlist: ShortlistProposalDetailsWithContact | ShortlistProposalDetails | None = None
    rediscovery: RediscoveryProposalDetailsWithContact | RediscoveryProposalDetails | None = None
    what_if: WhatIfProposalDetails | None = None


class CampaignSummary(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    brief: str
    target_count: int
    status: CampaignStatus
    escalation_reason: str | None
    error_code: str | None
    reflection_count: int
    revision_count: int
    cost_cap_usd: float
    total_cost_usd: float
    created_by: uuid.UUID
    decided_by: uuid.UUID | None
    created_at: datetime
    checkpoint_at: datetime | None
    finished_at: datetime | None
    updated_at: datetime


class CampaignDetail(CampaignSummary):
    events: list[CampaignEventOut]
    proposals: list[CampaignProposalOut]


# ---------------------------------------------------------------------------
# Internal helpers: DB, cost accounting, SSE, criteria matching, guardrails
# ---------------------------------------------------------------------------


def _psycopg_conn_string() -> str:
    url = os.environ["DATABASE_URL"]
    if url.startswith("postgresql+psycopg://"):
        return "postgresql://" + url.removeprefix("postgresql+psycopg://")
    return url


_CAMPAIGN_COST_SQL = text(
    "WITH event_usage_ids AS ("
    "  SELECT DISTINCT (u_id)::uuid AS id"
    "  FROM campaign_events e,"
    "    jsonb_array_elements_text("
    "      COALESCE(e.payload->'usage_entry_ids', CAST('[]' AS jsonb))"
    "    ) AS u_id"
    "  WHERE e.campaign_id = :campaign_id"
    ")"
    " SELECT COALESCE(SUM(u.cost_usd), 0) AS total_cost"
    " FROM ai_usage_entries u"
    " WHERE (u.ref_type = 'campaign' AND u.ref_id = :campaign_id)"
    "  OR ("
    "    u.ref_type = 'score_result'"
    "    AND u.ref_id IN ("
    "      SELECT s.id FROM score_results s"
    "      JOIN scoring_runs r ON r.id = s.scoring_run_id"
    "      WHERE r.campaign_id = :campaign_id"
    "    )"
    "  )"
    "  OR u.id IN (SELECT id FROM event_usage_ids)"
)


def _campaign_cost_sync(session: Session, campaign_id: uuid.UUID) -> Decimal:
    raw = session.scalar(_CAMPAIGN_COST_SQL, {"campaign_id": campaign_id})
    return Decimal(str(raw or 0))


async def _campaign_cost_async(db: AsyncSession, campaign_id: uuid.UUID) -> Decimal:
    raw = await db.scalar(_CAMPAIGN_COST_SQL, {"campaign_id": campaign_id})
    return Decimal(str(raw or 0))


def _publish_status(
    session: Session,
    user_id: uuid.UUID,
    *,
    job_id: uuid.UUID,
    campaign_id: uuid.UUID,
    campaign_status: CampaignStatus,
    escalation_reason: str | None = None,
    error_code: str | None = None,
    event_type: CampaignEventType | None = None,
) -> None:
    payload: dict[str, Any] = {
        "job_id": str(job_id),
        "campaign_id": str(campaign_id),
        "status": campaign_status,
    }
    if escalation_reason is not None:
        payload["escalation_reason"] = escalation_reason
    if error_code is not None:
        payload["error_code"] = error_code
    if event_type is not None:
        payload["event_type"] = event_type
    events.publish(session, user_id, "campaign.status", payload)


def _append_event(
    session: Session,
    tenant_id: uuid.UUID,
    campaign_id: uuid.UUID,
    event_type: CampaignEventType,
    payload: Mapping[str, Any],
) -> int:
    session.execute(
        text("SELECT 1 FROM campaigns WHERE id = :id FOR NO KEY UPDATE"),
        {"id": campaign_id},
    )
    seq = session.scalar(
        text("SELECT coalesce(max(seq), 0) + 1 FROM campaign_events WHERE campaign_id = :id"),
        {"id": campaign_id},
    )
    assert seq is not None
    session.execute(
        text(
            "INSERT INTO campaign_events (tenant_id, campaign_id, seq, type, payload)"
            " VALUES (:tenant_id, :campaign_id, :seq, :type, CAST(:payload AS jsonb))"
        ),
        {
            "tenant_id": tenant_id,
            "campaign_id": campaign_id,
            "seq": int(seq),
            "type": event_type,
            "payload": json.dumps(dict(payload), ensure_ascii=False),
        },
    )
    return int(seq)


def _touch_status(
    session: Session,
    campaign_id: uuid.UUID,
    job_id: uuid.UUID,
    user_id: uuid.UUID,
    new_status: Literal["PLANNING", "EXECUTING", "REFLECTING"],
) -> bool:
    """Move a non-cancelled running Campaign to new_status and refresh its heartbeat."""
    updated = session.execute(
        text(
            "UPDATE campaigns"
            " SET status = :status, enqueued_at = now(), updated_at = now()"
            " WHERE id = :id AND status IN ('PLANNING', 'EXECUTING', 'REFLECTING')"
            " RETURNING id"
        ),
        {"id": campaign_id, "status": new_status},
    ).one_or_none()
    if updated is None:
        return False
    _publish_status(
        session,
        user_id,
        job_id=job_id,
        campaign_id=campaign_id,
        campaign_status=new_status,
    )
    return True


def fail_campaign(
    session: Session,
    campaign_id: uuid.UUID,
    job_id: uuid.UUID,
    user_id: uuid.UUID,
    error_code: str,
    *,
    detail: str | None = None,
) -> None:
    """Transition a running Campaign to FAILED with error_code, event, Audit Log, and SSE."""
    row = session.execute(
        text(
            "UPDATE campaigns"
            " SET status = 'FAILED', error_code = :error_code,"
            "  finished_at = now(), updated_at = now()"
            " WHERE id = :id AND status IN ('PLANNING', 'EXECUTING', 'REFLECTING')"
            " RETURNING status"
        ),
        {"id": campaign_id, "error_code": error_code},
    ).one_or_none()
    if row is None:
        return
    event_payload: dict[str, Any] = {"error_code": error_code}
    if detail:
        event_payload["detail"] = detail
    _append_event(session, session.info["tenant_id"], campaign_id, "ERROR", event_payload)
    audit.record(
        session,
        actor_type="SYSTEM",
        campaign_id=campaign_id,
        action="job.campaign_failed",
        entity_id=job_id,
        after={"campaign_id": str(campaign_id), "status": "FAILED", "error_code": error_code},
    )
    _publish_status(
        session,
        user_id,
        job_id=job_id,
        campaign_id=campaign_id,
        campaign_status="FAILED",
        error_code=error_code,
        event_type="ERROR",
    )


def _weights_match(run_weights: Mapping[str, Any], job_weights: Mapping[str, float]) -> bool:
    return all(
        round(float(run_weights.get(axis, -1.0)), 4) == round(job_weights[axis], 4)
        for axis in ("technical", "soft_skills", "experience")
    )


def _criteria_match(
    run_snapshot: Mapping[str, Any] | None,
    job_criteria: Mapping[str, Any] | None,
    title: str,
    level: str,
) -> bool:
    if run_snapshot is None or job_criteria is None:
        return False
    expected = {**dict(job_criteria), "title": title, "level": level}
    return dict(run_snapshot) == expected


def _load_matching_scored_applications(
    session: Session,
    job_id: uuid.UUID,
    job_criteria: Mapping[str, Any] | None,
    job_title: str,
    job_level: str,
    job_weights: Mapping[str, float],
) -> tuple[dict[uuid.UUID, Any], uuid.UUID | None]:
    """Newest valid SCORED score_results row per active Application matching current criteria."""
    if job_criteria is None:
        return {}, None
    rows = session.execute(
        text(
            "SELECT s.id AS score_result_id, s.scoring_run_id, s.application_id, a.stage,"
            "  a.version AS application_version,"
            "  s.technical_score, s.soft_skills_score, s.experience_score,"
            "  s.total_score, s.must_have_coverage, s.must_have_detail, s.rubric_grades,"
            "  s.cv_document_id,"
            "  r.criteria_snapshot, r.weights, r.created_at AS run_created_at,"
            "  q.status AS iq_status"
            " FROM score_results s"
            " JOIN scoring_runs r ON r.id = s.scoring_run_id"
            " JOIN applications a ON a.id = s.application_id"
            " LEFT JOIN interview_question_sets q ON q.score_result_id = s.id"
            " WHERE r.job_id = :job_id"
            "  AND s.status = 'SCORED'"
            "  AND s.cv_document_id = a.cv_document_id"
            "  AND a.stage NOT IN ('HIRED', 'REJECTED')"
            " ORDER BY r.created_at DESC, r.id DESC"
        ),
        {"job_id": job_id},
    ).all()
    matched: dict[uuid.UUID, Any] = {}
    latest_run_id: uuid.UUID | None = None
    for row in rows:
        if not (
            _weights_match(row.weights, job_weights)
            and _criteria_match(row.criteria_snapshot, job_criteria, job_title, job_level)
        ):
            continue
        if latest_run_id is None:
            latest_run_id = row.scoring_run_id
        if row.application_id not in matched:
            matched[row.application_id] = row
    return matched, latest_run_id


def _validate_models_configured(*, require_extraction: bool = True) -> tuple[str, str | None, str]:
    """Verify configured models are priced and the embedding model has a calibrated threshold."""
    reasoning_model = os.environ.get("LLM_REASONING_MODEL", "").strip()
    extraction_model = os.environ.get("LLM_EXTRACTION_MODEL", "").strip() or None
    embedding_model = os.environ.get("EMBEDDING_MODEL", "").strip()

    if not reasoning_model or not usage.priced(reasoning_model):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The reasoning AI model has no price in the ledger"
        )
    if extraction_model is not None and not usage.priced(extraction_model):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The extraction AI model has no price in the ledger",
        )
    if require_extraction and extraction_model is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The extraction AI model is not configured"
        )
    if not embedding_model or not usage.priced(embedding_model):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The embedding model has no price in the ledger"
        )
    if threshold(embedding_model) is None:
        log.error("no similarity threshold for model %s in THRESHOLDS", embedding_model)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The embedding model has no similarity threshold"
        )
    return reasoning_model, extraction_model, embedding_model


# ---------------------------------------------------------------------------
# Derived-only Agent Tools (FR-A0 hard capability check)
# ---------------------------------------------------------------------------


def get_campaign_context(session: Session, job_id: uuid.UUID) -> dict[str, Any]:
    """Read-only context snapshot for PLAN and REFLECT (no CV text, no candidate PII)."""
    job = session.execute(
        text(
            "SELECT id, title, level, status, parse_status, criteria, criteria_confirmed_at,"
            "  jd_document_key,"
            "  criteria_embedding::text AS criteria_embedding_text, criteria_embedding_model,"
            "  weight_technical, weight_soft_skills, weight_experience"
            " FROM jobs WHERE id = :job_id"
        ),
        {"job_id": job_id},
    ).one()
    job_weights = {
        "technical": float(job.weight_technical),
        "soft_skills": float(job.weight_soft_skills),
        "experience": float(job.weight_experience),
    }
    must_have_count = 0
    if isinstance(job.criteria, Mapping):
        skills = job.criteria.get("skills")
        if isinstance(skills, list):
            must_have_count = sum(
                1 for s in skills if isinstance(s, Mapping) and s.get("must_have")
            )

    app_stats = session.execute(
        text(
            "SELECT"
            "  count(*) FILTER (WHERE a.stage NOT IN ('HIRED', 'REJECTED')) AS active_apps,"
            "  count(*) FILTER ("
            "    WHERE a.stage NOT IN ('HIRED', 'REJECTED') AND d.parse_status = 'PARSED'"
            "      AND d.parsed_profile IS NOT NULL"
            "  ) AS active_parsed_apps,"
            "  count(DISTINCT d.id) FILTER ("
            "    WHERE a.stage NOT IN ('HIRED', 'REJECTED') AND d.parse_status = 'PENDING'"
            "  ) AS pending_cv_docs"
            " FROM applications a JOIN cv_documents d ON d.id = a.cv_document_id"
            " WHERE a.job_id = :job_id"
        ),
        {"job_id": job_id},
    ).one()

    matched_scores, latest_run_id = _load_matching_scored_applications(
        session, job_id, job.criteria, job.title, job.level, job_weights
    )
    qualified_count = 0
    must_have_blocked_count = 0
    near_threshold_count = 0
    for row in matched_scores.values():
        coverage = float(row.must_have_coverage)
        total = float(row.total_score)
        if is_qualified(stage=row.stage, must_have_coverage=coverage, total=total):
            qualified_count += 1
        elif coverage < 1.0:
            must_have_blocked_count += 1
        elif 45.0 <= total < 60.0:
            near_threshold_count += 1

    active_parsed = int(app_stats.active_parsed_apps or 0)
    scored_count = len(matched_scores)
    unscored_active_count = max(0, active_parsed - scored_count)

    embedding_model = rediscovery.configured_embedding_model()
    eligible_talent_pool_count = 0
    promising_talent_pool_count: int | None = None
    if embedding_model is not None:
        eligible_talent_pool_count = int(
            session.scalar(
                text(
                    "SELECT count(*)"
                    " FROM cv_documents d JOIN candidates c ON c.id = d.candidate_id"
                    f" WHERE {rediscovery._ELIGIBLE_CV_WHERE}"
                ),
                {"job_id": job_id, "embedding_model": embedding_model},
            )
            or 0
        )
        if (
            eligible_talent_pool_count > 0
            and job.criteria_embedding_text is not None
            and job.criteria_embedding_model == embedding_model
        ):
            session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
            promising_talent_pool_count = int(
                session.scalar(
                    text(
                        "SELECT count(*) FILTER ("
                        "  WHERE (1 - (sub.embedding <=> CAST(:job_embedding AS vector)))"
                        "    >= :min_similarity"
                        ")"
                        " FROM ("
                        "  SELECT d.embedding"
                        "  FROM cv_documents d JOIN candidates c ON c.id = d.candidate_id"
                        f"  WHERE {rediscovery._ELIGIBLE_CV_WHERE}"
                        "  ORDER BY d.embedding <=> CAST(:job_embedding AS vector) ASC"
                        f"  LIMIT {rediscovery.MAX_REDISCOVERY_CANDIDATES}"
                        ") sub"
                    ),
                    {
                        "job_id": job_id,
                        "embedding_model": embedding_model,
                        "job_embedding": str(job.criteria_embedding_text),
                        "min_similarity": REDISCOVERY_MIN_SIMILARITY,
                    },
                )
                or 0
            )
        elif eligible_talent_pool_count == 0:
            promising_talent_pool_count = 0

    return {
        "job_title": job.title,
        "job_level": job.level,
        "job_status": job.status,
        "parse_status": job.parse_status,
        "has_criteria": job.criteria is not None,
        "criteria_confirmed": job.criteria_confirmed_at is not None,
        "has_jd_document": job.jd_document_key is not None,
        "must_have_count": must_have_count,
        "weights": {axis: round(val * 100) for axis, val in job_weights.items()},
        "active_application_count": int(app_stats.active_apps or 0),
        "active_parsed_application_count": active_parsed,
        "pending_cv_count": int(app_stats.pending_cv_docs or 0),
        "matching_scoring_run_id": str(latest_run_id) if latest_run_id else None,
        "scored_count": scored_count,
        "unscored_active_count": unscored_active_count,
        "qualified_count": qualified_count,
        "must_have_blocked_count": must_have_blocked_count,
        "near_threshold_count": near_threshold_count,
        "eligible_talent_pool_count": eligible_talent_pool_count,
        "promising_talent_pool_count": promising_talent_pool_count,
    }


def _check_guardrails(
    tenant_id: uuid.UUID,
    campaign_id: uuid.UUID,
    job_id: uuid.UUID,
    created_by: uuid.UUID,
    cost_cap_usd: Decimal,
    started_monotonic: float,
    planned_calls: Mapping[usage.FeatureName, int],
    *,
    extra_spent_usd: Decimal = Decimal(0),
) -> tuple[str | None, str | None]:
    """Return (stop_status, error_code) if the turn must halt, else (None, None)."""
    with tenant_session(tenant_id) as session:
        current = session.scalar(
            text("SELECT status FROM campaigns WHERE id = :id"), {"id": campaign_id}
        )
        if current == "CANCELLED":
            return "CANCELLED", None
        if current not in RUNNING_STATUSES:
            return str(current), None

        elapsed = time.monotonic() - started_monotonic
        if elapsed > MAX_TURN_SECONDS:
            fail_campaign(
                session,
                campaign_id,
                job_id,
                created_by,
                "TIME_BUDGET_EXCEEDED",
                detail=f"Turn exceeded {int(MAX_TURN_SECONDS)}s machine time budget",
            )
            return "FAILED", "TIME_BUDGET_EXCEEDED"

        spent = _campaign_cost_sync(session, campaign_id) + extra_spent_usd
        estimated = (
            usage.estimate_cost_sync(session, planned_calls) if planned_calls else Decimal(0)
        )
        if spent + estimated > cost_cap_usd:
            fail_campaign(
                session,
                campaign_id,
                job_id,
                created_by,
                "COST_CAP_EXCEEDED",
                detail=f"Spent {spent:.4f} + est {estimated:.4f} > cap {cost_cap_usd:.2f}",
            )
            return "FAILED", "COST_CAP_EXCEEDED"

        if planned_calls:
            try:
                usage.check_budget_sync(session, planned_calls)
            except HTTPException:
                fail_campaign(
                    session,
                    campaign_id,
                    job_id,
                    created_by,
                    "AI_BUDGET_EXCEEDED",
                    detail="Tenant monthly AI budget exceeded",
                )
                return "FAILED", "AI_BUDGET_EXCEEDED"

        # Refresh heartbeat so beat sweep knows this Campaign is actively running.
        session.execute(
            text("UPDATE campaigns SET enqueued_at = now(), updated_at = now() WHERE id = :id"),
            {"id": campaign_id},
        )
    return None, None


def _tool_parse_job(
    tenant_id: uuid.UUID,
    campaign_id: uuid.UUID,
    job_id: uuid.UUID,
    created_by: uuid.UUID,
    cost_cap_usd: Decimal,
    started_monotonic: float,
) -> tuple[dict[str, Any], str | None, str | None]:
    """Parse the Job's JD Document into criteria without confirming (FR-A0 invariant)."""
    stop, err = _check_guardrails(
        tenant_id,
        campaign_id,
        job_id,
        created_by,
        cost_cap_usd,
        started_monotonic,
        {"JOB_PARSE": 1},
    )
    if stop is not None:
        return {"skipped": stop}, stop, err

    with tenant_session(tenant_id) as session:
        job = session.execute(
            text(
                "SELECT id, jd_document_key, criteria, criteria_confirmed_at, parse_status"
                " FROM jobs WHERE id = :id FOR NO KEY UPDATE"
            ),
            {"id": job_id},
        ).one()
        if job.criteria_confirmed_at is not None:
            return {"status": "SKIPPED", "reason": "criteria_already_confirmed"}, None, None
        if job.criteria is not None:
            return {"status": "SKIPPED", "reason": "criteria_already_present"}, None, None
        if not job.jd_document_key:
            return {"status": "SKIPPED", "reason": "no_jd_document"}, None, None

        model = os.environ.get("LLM_EXTRACTION_MODEL") or os.environ["LLM_REASONING_MODEL"]
        if not usage.priced(model):
            fail_campaign(session, campaign_id, job_id, created_by, "UNPRICED_MODEL")
            return {"status": "FAILED", "error_code": "UNPRICED_MODEL"}, "FAILED", "UNPRICED_MODEL"

        usage_ids: list[str] = []
        try:
            jd_text = extract_text(storage.get(job.jd_document_key))
            llm = llm_from_env(model, max_retries=0)
            with ai.llm_call(session, tenant_id):
                parsed = parsing.parse_job(jd_text, llm)
            uid = usage.record_id(session, created_by, "JOB_PARSE", parsed.usage, "job", job_id)
            usage_ids.append(str(uid))
        except TaskPredicate:
            raise
        except ExtractionError as e:
            return {"status": "FAILED", "error_code": e.code}, None, None
        except Exception as e:
            if is_transient_error(e):
                code = ai.retry_transient_error(e)
                fail_campaign(session, campaign_id, job_id, created_by, code)
                return {"status": "FAILED", "error_code": code}, "FAILED", code
            if isinstance(e, UnusableResponse):
                uid = usage.record_id(session, created_by, "JOB_PARSE", e.usage, "job", job_id)
                usage_ids.append(str(uid))
            return (
                {
                    "status": "FAILED",
                    "error_code": "PARSE_FAILED",
                    "usage_entry_ids": usage_ids,
                },
                None,
                None,
            )

        data = parsed.data
        verification = parsed.verification | {
            field: "NEEDS_REVIEW" for field in ("title", "level") if data[field] is None
        }
        # Deliberately keep criteria_confirmed_at = NULL (never confirm on Recruiter's behalf).
        session.execute(
            text(
                "UPDATE jobs SET title = coalesce(:title, title), level = coalesce(:level, level),"
                "  department = :department, location = :location, work_mode = :work_mode,"
                "  criteria = CAST(:criteria AS jsonb),"
                "  criteria_verification = CAST(:verification AS jsonb),"
                "  parse_status = 'SUCCEEDED', parse_error = NULL, updated_at = now()"
                " WHERE id = :id AND criteria_confirmed_at IS NULL"
            ),
            {
                "id": job_id,
                **{f: data[f] for f in ("title", "level", "department", "location", "work_mode")},
                "criteria": json.dumps({f: data[f] for f in Criteria.model_fields}),
                "verification": json.dumps(verification),
            },
        )
        audit.record(
            session,
            actor_type="SYSTEM",
            campaign_id=campaign_id,
            action="job.parsed",
            entity_id=job_id,
            before={"parse_status": job.parse_status},
            after={"parse_status": "SUCCEEDED", "parse_error": None},
        )
        events.publish(
            session, created_by, "job.parsed", {"job_id": str(job_id), "parse_status": "SUCCEEDED"}
        )
        return (
            {
                "status": "SUCCEEDED",
                "skills_count": len(data.get("skills") or []),
                "usage_entry_ids": usage_ids,
            },
            None,
            None,
        )


def _tool_parse_pending_cvs(
    tenant_id: uuid.UUID,
    campaign_id: uuid.UUID,
    job_id: uuid.UUID,
    created_by: uuid.UUID,
    cost_cap_usd: Decimal,
    started_monotonic: float,
) -> tuple[dict[str, Any], str | None, str | None]:
    """Parse each pending CV Document of the Job's active Applications independently."""
    with tenant_session(tenant_id) as session:
        cv_ids = list(
            session.scalars(
                text(
                    "SELECT DISTINCT d.id"
                    " FROM cv_documents d"
                    " JOIN applications a ON a.cv_document_id = d.id"
                    " WHERE a.job_id = :job_id"
                    "  AND a.stage NOT IN ('HIRED', 'REJECTED')"
                    "  AND d.parse_status = 'PENDING'"
                    " ORDER BY d.id"
                ),
                {"job_id": job_id},
            ).all()
        )
    if not cv_ids:
        return {"status": "SKIPPED", "parsed": 0, "failed": 0, "usage_entry_ids": []}, None, None

    model = os.environ.get("LLM_EXTRACTION_MODEL") or os.environ["LLM_REASONING_MODEL"]
    parsed_count = 0
    failed_count = 0
    usage_ids: list[str] = []
    in_flight_cost = Decimal(0)

    for cv_id in cv_ids:
        planned: dict[usage.FeatureName, int] = {"CV_PARSE": 1}
        if rediscovery.configured_embedding_model() is not None:
            planned["EMBEDDING"] = 1
        stop, err = _check_guardrails(
            tenant_id,
            campaign_id,
            job_id,
            created_by,
            cost_cap_usd,
            started_monotonic,
            planned,
            extra_spent_usd=in_flight_cost,
        )
        if stop is not None:
            return (
                {
                    "status": stop,
                    "parsed": parsed_count,
                    "failed": failed_count,
                    "usage_entry_ids": usage_ids,
                },
                stop,
                err,
            )

        # Each CV Document parses in its own independent transaction (FR-A1.2 error isolation).
        with tenant_session(tenant_id) as file_session:
            doc = file_session.execute(
                text(
                    "SELECT id, storage_key FROM cv_documents"
                    " WHERE id = :id AND parse_status = 'PENDING' FOR UPDATE"
                ),
                {"id": cv_id},
            ).one_or_none()
            if doc is None:
                continue
            if not usage.priced(model):
                file_session.execute(
                    text("UPDATE cv_documents SET parse_status = 'FAILED' WHERE id = :id"),
                    {"id": cv_id},
                )
                failed_count += 1
                continue
            try:
                cv_text = extract_text(storage.get(doc.storage_key))
                llm = llm_from_env(model, max_retries=0)
                with ai.llm_call(file_session, tenant_id):
                    parsed = parsing.parse_cv(cv_text, llm)
                blind = parsing.blind_profile(parsed.data)
                embedded = rediscovery.embed_blind_profile(file_session, tenant_id, blind)
                embedding_literal = embedded[0] if embedded is not None else None
                embedding_model = embedded[1] if embedded is not None else None
                embedded_result = embedded[2] if embedded is not None else None

                file_session.execute(
                    text(
                        "UPDATE cv_documents SET parse_status = 'PARSED',"
                        "  parsed_profile = CAST(:parsed AS jsonb),"
                        "  blind_profile = CAST(:blind AS jsonb),"
                        "  field_verification = CAST(:verification AS jsonb),"
                        "  embedding = CAST(:embedding AS vector),"
                        "  embedding_model = :embedding_model,"
                        "  parser_model = :model, parsed_at = now()"
                        " WHERE id = :id"
                    ),
                    {
                        "id": cv_id,
                        "parsed": json.dumps(parsed.data),
                        "blind": json.dumps(blind),
                        "verification": json.dumps(parsed.verification),
                        "embedding": embedding_literal,
                        "embedding_model": embedding_model,
                        "model": parsed.usage.model,
                    },
                )
                uid = usage.record_id(
                    file_session, created_by, "CV_PARSE", parsed.usage, "cv_document", cv_id
                )
                usage_ids.append(str(uid))
                in_flight_cost += usage_cost(parsed.usage)
                if embedded_result is not None:
                    euid = usage.record_id(
                        file_session,
                        created_by,
                        "EMBEDDING",
                        embedded_result.usage,
                        "cv_document",
                        cv_id,
                    )
                    usage_ids.append(str(euid))
                    in_flight_cost += usage_cost(embedded_result.usage)
                parsed_count += 1
            except TaskPredicate:
                raise
            except Exception as e:
                if is_transient_error(e):
                    code = ai.retry_transient_error(e)
                    file_session.execute(
                        text("UPDATE cv_documents SET parse_status = 'FAILED' WHERE id = :id"),
                        {"id": cv_id},
                    )
                    log.warning(
                        "transient error parsing CV %s in campaign %s: %s", cv_id, campaign_id, code
                    )
                    failed_count += 1
                else:
                    log.warning("isolated CV parse error for %s in campaign %s", cv_id, campaign_id)
                    if isinstance(e, UnusableResponse):
                        uid = usage.record_id(
                            file_session, created_by, "CV_PARSE", e.usage, "cv_document", cv_id
                        )
                        usage_ids.append(str(uid))
                        in_flight_cost += usage_cost(e.usage)
                    file_session.execute(
                        text("UPDATE cv_documents SET parse_status = 'FAILED' WHERE id = :id"),
                        {"id": cv_id},
                    )
                    failed_count += 1

    return (
        {
            "status": "SUCCEEDED",
            "parsed": parsed_count,
            "failed": failed_count,
            "usage_entry_ids": usage_ids,
        },
        None,
        None,
    )


def _tool_run_scoring(
    tenant_id: uuid.UUID,
    campaign_id: uuid.UUID,
    job_id: uuid.UUID,
    created_by: uuid.UUID,
    cost_cap_usd: Decimal,
    started_monotonic: float,
) -> tuple[dict[str, Any], str | None, str | None, str | None]:
    """Score active parsed Applications lacking a valid Score Result for current criteria."""
    with tenant_session(tenant_id) as session:
        job = session.execute(
            text(
                "SELECT id, title, level, criteria, weight_technical, weight_soft_skills,"
                "  weight_experience"
                " FROM jobs WHERE id = :job_id"
            ),
            {"job_id": job_id},
        ).one()
        if job.criteria is None:
            return {"status": "SKIPPED", "reason": "no_criteria"}, None, None, None
        job_weights = {
            "technical": float(job.weight_technical),
            "soft_skills": float(job.weight_soft_skills),
            "experience": float(job.weight_experience),
        }
        matched, latest_run_id = _load_matching_scored_applications(
            session, job_id, job.criteria, job.title, job.level, job_weights
        )
        all_active = session.execute(
            text(
                "SELECT a.id, a.cv_document_id"
                " FROM applications a JOIN cv_documents d ON d.id = a.cv_document_id"
                " WHERE a.job_id = :job_id"
                "  AND a.stage NOT IN ('HIRED', 'REJECTED')"
                "  AND d.parse_status = 'PARSED'"
                "  AND d.parsed_profile IS NOT NULL"
                " ORDER BY a.created_at ASC, a.id ASC"
            ),
            {"job_id": job_id},
        ).all()
        to_score = [row for row in all_active if row.id not in matched]
        if not to_score:
            return (
                {
                    "status": "SKIPPED",
                    "reason": "already_scored",
                    "scored": 0,
                    "failed": 0,
                    "scoring_run_id": str(latest_run_id) if latest_run_id else None,
                },
                None,
                None,
                str(latest_run_id) if latest_run_id else None,
            )

    model = os.environ["LLM_REASONING_MODEL"]
    embedding_model = os.environ["EMBEDDING_MODEL"]
    if not (usage.priced(model) and usage.priced(embedding_model) and threshold(embedding_model)):
        with tenant_session(tenant_id) as session:
            fail_campaign(session, campaign_id, job_id, created_by, "UNPRICED_MODEL")
        return (
            {"status": "FAILED", "error_code": "UNPRICED_MODEL"},
            "FAILED",
            "UNPRICED_MODEL",
            None,
        )

    stop, err = _check_guardrails(
        tenant_id,
        campaign_id,
        job_id,
        created_by,
        cost_cap_usd,
        started_monotonic,
        {"SCORING": 1, "EMBEDDING": 1},
    )
    if stop is not None:
        return {"status": stop, "scored": 0, "failed": 0}, stop, err, None

    with tenant_session(tenant_id) as session:
        run_id: uuid.UUID = session.execute(
            text(
                "INSERT INTO scoring_runs (tenant_id, job_id, campaign_id, trigger_mode, weights,"
                "  criteria_snapshot, model, embedding_model, prompt_version, rubric_version,"
                "  status, created_by)"
                " SELECT tenant_id, id, :campaign_id, 'AGENT',"
                "  jsonb_build_object('technical', weight_technical,"
                "    'soft_skills', weight_soft_skills, 'experience', weight_experience),"
                "  criteria || jsonb_build_object('title', title, 'level', level),"
                "  :model, :embedding_model, :prompt_version, :rubric_version, 'RUNNING',"
                "  :user_id"
                " FROM jobs WHERE id = :job_id RETURNING id"
            ),
            {
                "job_id": job_id,
                "campaign_id": campaign_id,
                "model": model,
                "embedding_model": embedding_model,
                "prompt_version": PROMPT_VERSION,
                "rubric_version": RUBRIC_VERSION,
                "user_id": created_by,
            },
        ).scalar_one()
        for app_row in to_score:
            session.execute(
                text(
                    "INSERT INTO score_results (tenant_id, scoring_run_id, application_id,"
                    "  cv_document_id, status, attempts, enqueued_at)"
                    " VALUES (:tenant_id, :run_id, :app_id, :cv_id, 'PENDING', 1, now())"
                ),
                {
                    "tenant_id": tenant_id,
                    "run_id": run_id,
                    "app_id": app_row.id,
                    "cv_id": app_row.cv_document_id,
                },
            )
        audit.record(
            session,
            actor_type="AGENT",
            actor_user_id=created_by,
            campaign_id=campaign_id,
            action="job.scoring_run_started",
            entity_id=job_id,
            after={"scoring_run_id": str(run_id), "application_count": len(to_score)},
        )

    def _cleanup_pending_scores(reason_code: str) -> None:
        with tenant_session(tenant_id) as cleanup_session:
            pending_rows = cleanup_session.execute(
                text(
                    "SELECT id, application_id FROM score_results"
                    " WHERE scoring_run_id = :run_id AND status = 'PENDING'"
                    " FOR UPDATE"
                ),
                {"run_id": run_id},
            ).all()
            for pending in pending_rows:
                scoring_runs.fail_result(
                    cleanup_session,
                    pending.id,
                    created_by,
                    job_id,
                    str(run_id),
                    str(pending.application_id),
                    reason_code,
                )

    scored_count = 0
    failed_count = 0
    for app_row in to_score:
        stop, err = _check_guardrails(
            tenant_id,
            campaign_id,
            job_id,
            created_by,
            cost_cap_usd,
            started_monotonic,
            {"SCORING": 1, "EMBEDDING": 1},
        )
        if stop is not None:
            _cleanup_pending_scores(err or "CANCELLED")
            return (
                {
                    "status": stop,
                    "scoring_run_id": str(run_id),
                    "scored": scored_count,
                    "failed": failed_count,
                },
                stop,
                err,
                str(run_id),
            )

        try:
            with tenant_session(tenant_id) as item_session:
                row = item_session.execute(
                    text(
                        "SELECT s.id, r.job_id, r.criteria_snapshot, r.weights, r.model,"
                        "  r.embedding_model, r.created_at AS run_created_at, r.created_by,"
                        "  d.parsed_profile, d.storage_key AS cv_key, j.jd_document_key AS jd_key"
                        " FROM score_results s JOIN scoring_runs r ON r.id = s.scoring_run_id"
                        "  JOIN cv_documents d ON d.id = s.cv_document_id"
                        "  JOIN jobs j ON j.id = r.job_id"
                        " WHERE s.scoring_run_id = :run_id AND s.application_id = :application_id"
                        "  AND s.status = 'PENDING' FOR UPDATE OF s"
                    ),
                    {"run_id": run_id, "application_id": app_row.id},
                ).one_or_none()
                if row is None:
                    continue
                result, error = scoring_runs.execute_scoring_call(
                    item_session,
                    tenant_id,
                    row,
                    as_of=row.run_created_at.date(),
                    ref_type="score_result",
                    llm_factory=llm_from_env,
                    embedder_factory=embedder_from_env,
                )
                if error is None and result is not None:
                    item_session.execute(
                        text(
                            "UPDATE score_results SET status = 'SCORED',"
                            "  technical_score = :technical, soft_skills_score = :soft_skills,"
                            "  experience_score = :experience, total_score = :total,"
                            "  must_have_coverage = :coverage,"
                            "  must_have_detail = CAST(:detail AS jsonb),"
                            "  experience_detail = CAST(:timeline AS jsonb),"
                            "  rubric_grades = CAST(:rubric AS jsonb),"
                            "  fit_gap_report = CAST(:report AS jsonb),"
                            "  grounding_rate = :grounding, error_code = NULL"
                            " WHERE id = :id"
                        ),
                        scoring_runs.scored_update_params(row.id, result),
                    )
                    audit.record(
                        item_session,
                        actor_type="SYSTEM",
                        campaign_id=campaign_id,
                        action="application.scored",
                        entity_id=app_row.id,
                        before={"status": "PENDING"},
                        after={
                            "scoring_run_id": str(run_id),
                            "status": "SCORED",
                            "total_score": result.total,
                        },
                    )
                    scoring_runs._finished(
                        item_session, created_by, job_id, str(run_id), str(app_row.id), "SCORED"
                    )
                    scored_count += 1
                else:
                    scoring_runs.fail_result(
                        item_session,
                        row.id,
                        created_by,
                        job_id,
                        str(run_id),
                        str(app_row.id),
                        error or "SCORING_FAILED",
                    )
                    failed_count += 1
        except TaskPredicate:
            _cleanup_pending_scores("LLM_UNAVAILABLE")
            raise

    return (
        {
            "status": "SUCCEEDED",
            "scoring_run_id": str(run_id),
            "scored": scored_count,
            "failed": failed_count,
        },
        None,
        None,
        str(run_id),
    )


def _tool_rediscover_candidates(
    tenant_id: uuid.UUID,
    campaign_id: uuid.UUID,
    job_id: uuid.UUID,
    created_by: uuid.UUID,
    target_count: int,
    cost_cap_usd: Decimal,
    started_monotonic: float,
) -> tuple[dict[str, Any], list[dict[str, Any]], int, str | None, str | None]:
    """Retrieve eligible Talent Pool Candidates under Forced RLS and deep-score Top K into
    `rediscovery_scores` (FR-A1.6, FR-A0 invariant: zero Applications, zero emails)."""
    model = os.environ.get("LLM_REASONING_MODEL", "").strip()
    embedding_model = os.environ.get("EMBEDDING_MODEL", "").strip()
    if not (
        model
        and embedding_model
        and usage.priced(model)
        and usage.priced(embedding_model)
        and threshold(embedding_model) is not None
    ):
        with tenant_session(tenant_id) as session:
            fail_campaign(session, campaign_id, job_id, created_by, "UNPRICED_MODEL")
        return (
            {"status": "FAILED", "error_code": "UNPRICED_MODEL"},
            [],
            0,
            "FAILED",
            "UNPRICED_MODEL",
        )

    usage_ids: list[str] = []
    in_flight_cost = Decimal(0)
    top_k = min(max(target_count * 2, 5), rediscovery.DEFAULT_REDISCOVERY_SCORE_TOP_K)

    with tenant_session(tenant_id) as session:
        job = session.execute(
            text(
                "SELECT id, title, level, status, criteria, criteria_confirmed_at,"
                "  criteria_embedding::text AS criteria_embedding_text, criteria_embedding_model,"
                "  weight_technical, weight_soft_skills, weight_experience"
                " FROM jobs WHERE id = :job_id"
            ),
            {"job_id": job_id},
        ).one()
        if job.criteria is None:
            return {"status": "SKIPPED", "reason": "no_criteria"}, [], 0, None, None
        needs_embedding = (
            job.criteria_embedding_text is None or job.criteria_embedding_model != embedding_model
        )
        job_weights = {
            "technical": float(job.weight_technical),
            "soft_skills": float(job.weight_soft_skills),
            "experience": float(job.weight_experience),
        }
        job_title = str(job.title)
        job_level = str(job.level)
        job_criteria = dict(job.criteria)
        confirmed = job.criteria_confirmed_at is not None
        vector_literal: str | None = (
            str(job.criteria_embedding_text) if not needs_embedding else None
        )

    if needs_embedding:
        stop, err = _check_guardrails(
            tenant_id,
            campaign_id,
            job_id,
            created_by,
            cost_cap_usd,
            started_monotonic,
            {"EMBEDDING": 1},
        )
        if stop is not None:
            return {"status": stop, "usage_entry_ids": usage_ids}, [], 0, stop, err

        embed_input = job_embedding_text({**job_criteria, "title": job_title, "level": job_level})
        if not embed_input:
            return {"status": "SKIPPED", "reason": "empty_criteria"}, [], 0, None, None

        with tenant_session(tenant_id) as session:
            try:
                embedder = embedder_from_env(embedding_model, max_retries=0)
                with ai.llm_call(session, tenant_id):
                    embedded = embed_text(embed_input, embedder)
            except TaskPredicate:
                raise
            except Exception as e:
                if is_transient_error(e):
                    code = ai.retry_transient_error(e)
                    fail_campaign(session, campaign_id, job_id, created_by, code)
                    return {"status": "FAILED", "error_code": code}, [], 0, "FAILED", code
                return (
                    {"status": "FAILED", "error_code": "EMBEDDING_FAILED"},
                    [],
                    0,
                    None,
                    None,
                )
            vector_literal = rediscovery.format_vector(embedded.vector)
            # Cache embedding on `jobs` only when criteria are confirmed; keep unconfirmed intact.
            if confirmed:
                session.execute(
                    rediscovery._UPDATE_JOB_EMBEDDING,
                    {"job_id": job_id, "embedding": vector_literal, "model": embedding_model},
                )
            euid = usage.record_id(session, created_by, "EMBEDDING", embedded.usage, "job", job_id)
            usage_ids.append(str(euid))
            in_flight_cost += usage_cost(embedded.usage)

    assert vector_literal is not None

    # Retrieve Top K eligible Talent Pool candidates under Forced RLS with HNSW index.
    with tenant_session(tenant_id) as session:
        session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
        top_rows = session.execute(
            text(
                "SELECT"
                "  c.id AS candidate_id,"
                "  d.id AS cv_document_id,"
                "  (1 - (d.embedding <=> CAST(:job_embedding AS vector))) AS similarity,"
                "  rs.id AS score_id,"
                "  rs.status AS score_status,"
                "  rs.cv_document_id AS scored_cv_document_id,"
                "  rs.weights AS score_weights,"
                "  rs.criteria_snapshot AS score_criteria_snapshot,"
                "  rs.total_score,"
                "  rs.must_have_coverage"
                " FROM cv_documents d"
                " JOIN candidates c ON c.id = d.candidate_id"
                " LEFT JOIN rediscovery_scores rs"
                "   ON rs.job_id = :job_id AND rs.candidate_id = c.id"
                f" WHERE {rediscovery._ELIGIBLE_CV_WHERE}"
                " ORDER BY d.embedding <=> CAST(:job_embedding AS vector) ASC"
                " LIMIT :limit"
            ),
            {
                "job_id": job_id,
                "job_embedding": vector_literal,
                "embedding_model": embedding_model,
                "limit": top_k,
            },
        ).all()

    if not top_rows:
        return (
            {
                "status": "SKIPPED",
                "reason": "no_eligible_candidates",
                "retrieved": 0,
                "scored": 0,
                "qualified_count": 0,
                "usage_entry_ids": usage_ids,
            },
            [],
            0,
            None,
            None,
        )

    similarity_by_candidate: dict[uuid.UUID, float] = {
        row.candidate_id: round(float(row.similarity), 4) for row in top_rows
    }
    to_score = [
        row
        for row in top_rows
        if row.score_status != "PENDING"
        and not (
            row.score_status == "SCORED"
            and row.scored_cv_document_id == row.cv_document_id
            and _weights_match(row.score_weights or {}, job_weights)
            and _criteria_match(row.score_criteria_snapshot, job_criteria, job_title, job_level)
        )
    ]

    if to_score:
        stop, err = _check_guardrails(
            tenant_id,
            campaign_id,
            job_id,
            created_by,
            cost_cap_usd,
            started_monotonic,
            {"SCORING": 1, "EMBEDDING": 1},
            extra_spent_usd=in_flight_cost,
        )
        if stop is not None:
            return (
                {"status": stop, "retrieved": len(top_rows), "usage_entry_ids": usage_ids},
                [],
                0,
                stop,
                err,
            )

        with tenant_session(tenant_id) as session:
            queued_ids, params = rediscovery._upsert_score_params(
                job_id, to_score, model, embedding_model, created_by
            )
            session.execute(rediscovery._UPSERT_REDISCOVERY_SCORES, params)
            audit.record(
                session,
                actor_type="AGENT",
                actor_user_id=created_by,
                campaign_id=campaign_id,
                action="job.rediscovery_scoring_started",
                entity_id=job_id,
                after={"top_k": top_k, "candidate_count": len(queued_ids)},
            )

    def _cleanup_pending_rediscovery(reason_code: str) -> None:
        if not to_score:
            return
        with tenant_session(tenant_id) as cleanup_session:
            pending_rows = cleanup_session.execute(
                text(
                    "SELECT id, candidate_id FROM rediscovery_scores"
                    " WHERE job_id = :job_id AND candidate_id = ANY(CAST(:ids AS uuid[]))"
                    "  AND status = 'PENDING' FOR UPDATE"
                ),
                {"job_id": job_id, "ids": [r.candidate_id for r in to_score]},
            ).all()
            for pending in pending_rows:
                rediscovery.fail_score(
                    cleanup_session,
                    pending.id,
                    created_by,
                    job_id,
                    pending.candidate_id,
                    reason_code,
                )

    scored_count = 0
    failed_count = 0
    for cand_row in to_score:
        stop, err = _check_guardrails(
            tenant_id,
            campaign_id,
            job_id,
            created_by,
            cost_cap_usd,
            started_monotonic,
            {"SCORING": 1, "EMBEDDING": 1},
            extra_spent_usd=in_flight_cost,
        )
        if stop is not None:
            _cleanup_pending_rediscovery(err or "CANCELLED")
            return (
                {
                    "status": stop,
                    "retrieved": len(top_rows),
                    "scored": scored_count,
                    "failed": failed_count,
                    "usage_entry_ids": usage_ids,
                },
                [],
                0,
                stop,
                err,
            )

        try:
            with tenant_session(tenant_id) as item_session:
                row = item_session.execute(
                    text(
                        "SELECT rs.id, rs.job_id, rs.candidate_id, rs.criteria_snapshot,"
                        "  rs.weights, rs.model, rs.embedding_model, rs.created_at, rs.created_by,"
                        "  d.parsed_profile, d.storage_key AS cv_key, j.jd_document_key AS jd_key"
                        " FROM rediscovery_scores rs"
                        " JOIN cv_documents d ON d.id = rs.cv_document_id"
                        " JOIN jobs j ON j.id = rs.job_id"
                        " WHERE rs.job_id = :job_id AND rs.candidate_id = :candidate_id"
                        "  AND rs.status = 'PENDING' FOR UPDATE OF rs"
                    ),
                    {"job_id": job_id, "candidate_id": cand_row.candidate_id},
                ).one_or_none()
                if row is None:
                    continue
                before_usage_ids = list(
                    item_session.scalars(
                        text(
                            "SELECT id FROM ai_usage_entries"
                            " WHERE ref_type = 'rediscovery_score' AND ref_id = :rs_id"
                        ),
                        {"rs_id": row.id},
                    ).all()
                )
                result, error = scoring_runs.execute_scoring_call(
                    item_session,
                    tenant_id,
                    row,
                    as_of=row.created_at.date(),
                    ref_type="rediscovery_score",
                    llm_factory=llm_from_env,
                    embedder_factory=embedder_from_env,
                )
                u_rows = item_session.execute(
                    text(
                        "SELECT id, cost_usd FROM ai_usage_entries"
                        " WHERE ref_type = 'rediscovery_score' AND ref_id = :rs_id"
                        "  AND NOT (id = ANY(CAST(:before_ids AS uuid[])))"
                    ),
                    {"rs_id": row.id, "before_ids": before_usage_ids},
                ).all()
                for u_row in u_rows:
                    usage_ids.append(str(u_row.id))
                    in_flight_cost += Decimal(str(u_row.cost_usd or 0))

                if error is None and result is not None:
                    item_session.execute(
                        text(
                            "UPDATE rediscovery_scores SET status = 'SCORED',"
                            "  technical_score = :technical, soft_skills_score = :soft_skills,"
                            "  experience_score = :experience, total_score = :total,"
                            "  must_have_coverage = :coverage,"
                            "  must_have_detail = CAST(:detail AS jsonb),"
                            "  experience_detail = CAST(:timeline AS jsonb),"
                            "  rubric_grades = CAST(:rubric AS jsonb),"
                            "  fit_gap_report = CAST(:report AS jsonb),"
                            "  grounding_rate = :grounding, error_code = NULL, updated_at = now()"
                            " WHERE id = :id"
                        ),
                        scoring_runs.scored_update_params(row.id, result),
                    )
                    audit.record(
                        item_session,
                        actor_type="SYSTEM",
                        campaign_id=campaign_id,
                        action="rediscovery_score.scored",
                        entity_id=row.id,
                        before={"status": "PENDING"},
                        after={
                            "job_id": str(row.job_id),
                            "candidate_id": str(row.candidate_id),
                            "status": "SCORED",
                            "total_score": result.total,
                        },
                    )
                    events.publish(
                        item_session,
                        created_by,
                        "rediscovery.result",
                        {
                            "job_id": str(row.job_id),
                            "candidate_id": str(row.candidate_id),
                            "status": "SCORED",
                        },
                    )
                    scored_count += 1
                else:
                    rediscovery.fail_score(
                        item_session,
                        row.id,
                        created_by,
                        job_id,
                        cand_row.candidate_id,
                        error or "SCORING_FAILED",
                    )
                    failed_count += 1
        except TaskPredicate:
            _cleanup_pending_rediscovery("LLM_UNAVAILABLE")
            raise

    # Rank SCORED Rediscovery candidates and select qualified ones (PII-free summaries).
    with tenant_session(tenant_id) as session:
        rs_rows = session.execute(
            text(
                "SELECT id, candidate_id, cv_document_id, total_score, must_have_coverage"
                " FROM rediscovery_scores"
                " WHERE job_id = :job_id AND candidate_id = ANY(CAST(:ids AS uuid[]))"
                "  AND status = 'SCORED'"
            ),
            {"job_id": job_id, "ids": list(similarity_by_candidate)},
        ).all()

    qualified_items: list[tuple[float, float, str, dict[str, Any]]] = []
    for rs in rs_rows:
        total = float(rs.total_score)
        coverage = float(rs.must_have_coverage)
        sim = similarity_by_candidate.get(rs.candidate_id, 0.0)
        if not is_qualified(stage="SCREENING", must_have_coverage=coverage, total=total):
            continue
        qualified_items.append(
            (
                -total,
                -sim,
                str(rs.candidate_id),
                {
                    "candidate_id": str(rs.candidate_id),
                    "cv_document_id": str(rs.cv_document_id),
                    "rediscovery_score_id": str(rs.id),
                    "similarity": sim,
                    "total_score": total,
                    "must_have_coverage": coverage,
                    "qualified": True,
                },
            )
        )
    qualified_items.sort(key=lambda item: (item[0], item[1], item[2]))
    selected = [item[3] for item in qualified_items[:target_count]]
    return (
        {
            "status": "SUCCEEDED",
            "retrieved": len(top_rows),
            "scored": scored_count,
            "failed": failed_count,
            "qualified_count": len(selected),
            "candidate_ids": [c["candidate_id"] for c in selected],
            "usage_entry_ids": usage_ids,
        },
        selected,
        len(selected),
        None,
        None,
    )


def _extract_technical_grade(row: Any) -> int:
    grades = row.rubric_grades
    if isinstance(grades, Mapping):
        tech = grades.get("technical")
        if isinstance(tech, Mapping) and isinstance(tech.get("grade"), int):
            return max(1, min(5, int(tech["grade"])))
    # Fallback for minimal synthetic rows without rubric_grades.
    return max(1, min(5, round(1 + float(row.technical_score or 0.0) / 25.0)))


def _tool_simulate_criteria_change(
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Deterministic What-if analysis over stored Score Results (0 LLM calls, 0 Embedder calls)."""
    with tenant_session(tenant_id) as session:
        job = session.execute(
            text(
                "SELECT title, level, criteria, weight_technical, weight_soft_skills,"
                "  weight_experience"
                " FROM jobs WHERE id = :job_id"
            ),
            {"job_id": job_id},
        ).one()
        if job.criteria is None:
            return {"status": "SKIPPED", "reason": "no_criteria", "suggestion_count": 0}, []
        job_weights = {
            "technical": float(job.weight_technical),
            "soft_skills": float(job.weight_soft_skills),
            "experience": float(job.weight_experience),
        }
        matched, _ = _load_matching_scored_applications(
            session, job_id, job.criteria, job.title, job.level, job_weights
        )
    if not matched:
        return {"status": "SKIPPED", "reason": "no_scored_applications", "suggestion_count": 0}, []

    must_haves: list[str] = []
    raw_skills = job.criteria.get("skills") if isinstance(job.criteria, Mapping) else None
    if isinstance(raw_skills, list):
        for item in raw_skills:
            if isinstance(item, Mapping) and item.get("must_have") and item.get("name"):
                must_haves.append(str(item["name"]))

    weights_obj = Weights(
        technical=job_weights["technical"],
        soft_skills=job_weights["soft_skills"],
        experience=job_weights["experience"],
    )

    scored_apps: list[ScoredApplication] = []
    for app_id, row in matched.items():
        raw_matched = (
            row.must_have_detail.get("matched")
            if isinstance(row.must_have_detail, Mapping)
            else None
        )
        matched_skills = tuple(str(s) for s in raw_matched) if isinstance(raw_matched, list) else ()
        scored_apps.append(
            ScoredApplication(
                application_id=str(app_id),
                stage=str(row.stage),
                technical=float(row.technical_score or 0.0),
                soft_skills=float(row.soft_skills_score or 0.0),
                experience=float(row.experience_score or 0.0),
                technical_grade=_extract_technical_grade(row),
                matched=matched_skills,
            )
        )

    suggestions = simulate_criteria_change(scored_apps, must_haves, weights_obj)
    serialized = serialize_what_if_suggestions(suggestions, weights_obj)
    return (
        {
            "status": "SUCCEEDED",
            "suggestion_count": len(serialized),
            "best_gain": serialized[0]["gain"] if serialized else 0,
        },
        serialized,
    )


def _tool_draft_shortlist(
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    target_count: int,
) -> tuple[dict[str, Any], list[str], int]:
    """Select up to target_count active SCORED Applications, qualified first then Total Score."""
    with tenant_session(tenant_id) as session:
        job = session.execute(
            text(
                "SELECT title, level, criteria, weight_technical, weight_soft_skills,"
                "  weight_experience"
                " FROM jobs WHERE id = :job_id"
            ),
            {"job_id": job_id},
        ).one()
        job_weights = {
            "technical": float(job.weight_technical),
            "soft_skills": float(job.weight_soft_skills),
            "experience": float(job.weight_experience),
        }
        matched, _ = _load_matching_scored_applications(
            session, job_id, job.criteria, job.title, job.level, job_weights
        )
    ranked = []
    qualified_count = 0
    for app_id, row in matched.items():
        qualified = is_qualified(
            stage=row.stage,
            must_have_coverage=float(row.must_have_coverage),
            total=float(row.total_score),
        )
        if qualified:
            qualified_count += 1
        ranked.append((not qualified, -float(row.total_score), str(app_id)))
    ranked.sort()
    selected = [app_id for _, _, app_id in ranked[:target_count]]
    return (
        {
            "status": "SUCCEEDED",
            "selected_count": len(selected),
            "qualified_count": qualified_count,
            "application_ids": selected,
        },
        selected,
        qualified_count,
    )


def _tool_generate_interview_questions(
    tenant_id: uuid.UUID,
    campaign_id: uuid.UUID,
    job_id: uuid.UUID,
    created_by: uuid.UUID,
    application_ids: list[str],
    cost_cap_usd: Decimal,
    started_monotonic: float,
) -> tuple[dict[str, Any], str | None, str | None]:
    """Generate 4-part STAR questions for drafted Shortlist Applications lacking valid sets."""
    capped_ids = [
        uuid.UUID(aid)
        for aid in application_ids[: scoring_runs.MAX_INTERVIEW_QUESTION_APPLICATIONS]
    ]
    if not capped_ids:
        return {"status": "SKIPPED", "generated": 0, "failed": 0, "usage_entry_ids": []}, None, None

    with tenant_session(tenant_id) as session:
        job = session.execute(
            text(
                "SELECT title, level, criteria, weight_technical, weight_soft_skills,"
                "  weight_experience"
                " FROM jobs WHERE id = :job_id"
            ),
            {"job_id": job_id},
        ).one()
        job_weights = {
            "technical": float(job.weight_technical),
            "soft_skills": float(job.weight_soft_skills),
            "experience": float(job.weight_experience),
        }
        matched, _ = _load_matching_scored_applications(
            session, job_id, job.criteria, job.title, job.level, job_weights
        )
        needing = [
            matched[aid]
            for aid in capped_ids
            if aid in matched and matched[aid].iq_status != "SUCCEEDED"
        ]
        if not needing:
            return (
                {
                    "status": "SKIPPED",
                    "reason": "already_generated",
                    "generated": 0,
                    "failed": 0,
                    "usage_entry_ids": [],
                },
                None,
                None,
            )

    model = os.environ["LLM_REASONING_MODEL"]
    if not usage.priced(model):
        with tenant_session(tenant_id) as session:
            fail_campaign(session, campaign_id, job_id, created_by, "UNPRICED_MODEL")
        return {"status": "FAILED", "error_code": "UNPRICED_MODEL"}, "FAILED", "UNPRICED_MODEL"

    stop, err = _check_guardrails(
        tenant_id,
        campaign_id,
        job_id,
        created_by,
        cost_cap_usd,
        started_monotonic,
        {"INTERVIEW_Q": 1},
    )
    if stop is not None:
        return {"status": stop, "generated": 0, "failed": 0, "usage_entry_ids": []}, stop, err

    # Upsert PENDING interview_question_sets and record AGENT derived Audit Log.
    score_result_ids = [row.score_result_id for row in needing]
    by_run: dict[uuid.UUID, int] = {}
    for row in needing:
        by_run[row.scoring_run_id] = by_run.get(row.scoring_run_id, 0) + 1

    with tenant_session(tenant_id) as session:
        session.execute(
            text(
                "INSERT INTO interview_question_sets ("
                "  tenant_id, score_result_id, status, questions, model, prompt_version,"
                "  error_code, attempts, enqueued_at, created_by, created_at, updated_at"
                ")"
                " SELECT :tenant_id, sr_id, 'PENDING', NULL, :model, :prompt_version,"
                "   NULL, 1, now(), :user_id, now(), now()"
                " FROM unnest(CAST(:score_result_ids AS uuid[])) AS sr_id"
                " ON CONFLICT (score_result_id) DO UPDATE SET"
                "  status = 'PENDING', questions = NULL, model = EXCLUDED.model,"
                "  prompt_version = EXCLUDED.prompt_version, error_code = NULL,"
                "  attempts = 1, enqueued_at = now(), created_by = EXCLUDED.created_by,"
                "  updated_at = now()"
            ),
            {
                "tenant_id": tenant_id,
                "score_result_ids": score_result_ids,
                "model": model,
                "prompt_version": INTERVIEW_QUESTIONS_PROMPT_VERSION,
                "user_id": created_by,
            },
        )
        for run_id, count in by_run.items():
            audit.record(
                session,
                actor_type="AGENT",
                actor_user_id=created_by,
                campaign_id=campaign_id,
                action="job.interview_questions_requested",
                entity_id=job_id,
                after={"scoring_run_id": str(run_id), "application_count": count},
            )

    def _cleanup_pending_questions(reason_code: str) -> None:
        with tenant_session(tenant_id) as cleanup_session:
            pending_q = cleanup_session.execute(
                text(
                    "SELECT q.id, s.scoring_run_id, s.application_id"
                    " FROM interview_question_sets q"
                    " JOIN score_results s ON s.id = q.score_result_id"
                    " WHERE q.score_result_id = ANY(:ids) AND q.status = 'PENDING'"
                    " FOR UPDATE OF q"
                ),
                {"ids": score_result_ids},
            ).all()
            for pq in pending_q:
                scoring_runs.fail_interview_questions(
                    cleanup_session,
                    pq.id,
                    created_by,
                    job_id,
                    pq.scoring_run_id,
                    pq.application_id,
                    reason_code,
                )

    generated_count = 0
    failed_count = 0
    usage_ids: list[str] = []
    in_flight_cost = Decimal(0)

    for sr_id in score_result_ids:
        stop, err = _check_guardrails(
            tenant_id,
            campaign_id,
            job_id,
            created_by,
            cost_cap_usd,
            started_monotonic,
            {"INTERVIEW_Q": 1},
            extra_spent_usd=in_flight_cost,
        )
        if stop is not None:
            _cleanup_pending_questions(err or "CANCELLED")
            return (
                {
                    "status": stop,
                    "generated": generated_count,
                    "failed": failed_count,
                    "usage_entry_ids": usage_ids,
                },
                stop,
                err,
            )

        try:
            with tenant_session(tenant_id) as item_session:
                row = item_session.execute(
                    text(
                        "SELECT q.id, q.score_result_id, q.model, q.created_by,"
                        "  s.scoring_run_id, s.application_id, s.fit_gap_report, s.rubric_grades,"
                        "  r.job_id, r.criteria_snapshot,"
                        "  d.blind_profile, d.parsed_profile"
                        " FROM interview_question_sets q"
                        " JOIN score_results s ON s.id = q.score_result_id"
                        " JOIN scoring_runs r ON r.id = s.scoring_run_id"
                        " JOIN cv_documents d ON d.id = s.cv_document_id"
                        " WHERE q.score_result_id = :sr_id AND q.status = 'PENDING'"
                        " FOR UPDATE OF q"
                    ),
                    {"sr_id": sr_id},
                ).one_or_none()
                if row is None:
                    continue
                profile = row.blind_profile if row.blind_profile is not None else row.parsed_profile
                error_code = None
                generated = None
                if profile is None or row.fit_gap_report is None:
                    error_code = "QUESTION_GEN_FAILED"
                else:
                    try:
                        llm = llm_from_env(row.model, max_retries=0)
                        with ai.llm_call(item_session, tenant_id):
                            generated = generate_questions(
                                row.criteria_snapshot,
                                profile,
                                row.fit_gap_report,
                                row.rubric_grades,
                                llm,
                            )
                    except TaskPredicate:
                        raise
                    except Exception as e:
                        if is_transient_error(e):
                            error_code = ai.retry_transient_error(e)
                        else:
                            log.exception(
                                "generating interview questions for %s failed in campaign %s",
                                sr_id,
                                campaign_id,
                            )
                            error_code = "QUESTION_GEN_FAILED"
                            if isinstance(e, UnusableResponse):
                                uid = usage.record_id(
                                    item_session,
                                    created_by,
                                    "INTERVIEW_Q",
                                    e.usage,
                                    "interview_question_set",
                                    row.id,
                                )
                                usage_ids.append(str(uid))
                                in_flight_cost += usage_cost(e.usage)

                if error_code is None and generated is not None:
                    uid = usage.record_id(
                        item_session,
                        created_by,
                        "INTERVIEW_Q",
                        generated.usage,
                        "interview_question_set",
                        row.id,
                    )
                    usage_ids.append(str(uid))
                    in_flight_cost += usage_cost(generated.usage)
                    item_session.execute(
                        text(
                            "UPDATE interview_question_sets"
                            " SET status = 'SUCCEEDED', questions = CAST(:questions AS jsonb),"
                            "  model = :model, prompt_version = :prompt_version, error_code = NULL,"
                            "  updated_at = now()"
                            " WHERE id = :id"
                        ),
                        {
                            "id": row.id,
                            "questions": json.dumps(generated.as_dicts(), ensure_ascii=False),
                            "model": generated.model,
                            "prompt_version": generated.prompt_version,
                        },
                    )
                    audit.record(
                        item_session,
                        actor_type="SYSTEM",
                        campaign_id=campaign_id,
                        action="application.interview_questions_generated",
                        entity_id=row.application_id,
                        before={"status": "PENDING"},
                        after={
                            "scoring_run_id": str(row.scoring_run_id),
                            "status": "SUCCEEDED",
                            "question_count": len(generated.questions),
                        },
                    )
                    scoring_runs._questions_finished(
                        item_session,
                        created_by,
                        job_id,
                        row.scoring_run_id,
                        row.application_id,
                        "SUCCEEDED",
                    )
                    generated_count += 1
                else:
                    scoring_runs.fail_interview_questions(
                        item_session,
                        row.id,
                        created_by,
                        job_id,
                        row.scoring_run_id,
                        row.application_id,
                        error_code or "QUESTION_GEN_FAILED",
                    )
                    failed_count += 1
        except TaskPredicate:
            _cleanup_pending_questions("LLM_UNAVAILABLE")
            raise

    return (
        {
            "status": "SUCCEEDED",
            "generated": generated_count,
            "failed": failed_count,
            "usage_entry_ids": usage_ids,
        },
        None,
        None,
    )


# ---------------------------------------------------------------------------
# PostgreSQL Forced-RLS Backend for shared LangGraph StateGraph
# ---------------------------------------------------------------------------


class _PostgresCampaignBackend:
    """Implements `CampaignBackend` over PostgreSQL Forced RLS, Redis SSE, and Celery tasks."""

    def __init__(self, started_monotonic: float) -> None:
        self.started_monotonic = started_monotonic
        self.decision_error: _DecisionError | None = None

    @staticmethod
    def _ids(
        state: CampaignState,
    ) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, Decimal]:
        return (
            uuid.UUID(state["tenant_id"]),
            uuid.UUID(state["campaign_id"]),
            uuid.UUID(state["job_id"]),
            uuid.UUID(state["created_by"]),
            Decimal(state["cost_cap_usd"]),
        )

    def check_guardrails(
        self, state: CampaignState, planned_calls: Mapping[GuardrailFeature, int]
    ) -> tuple[str | None, str | None]:
        tenant_id, campaign_id, job_id, created_by, cost_cap = self._ids(state)
        return _check_guardrails(
            tenant_id,
            campaign_id,
            job_id,
            created_by,
            cost_cap,
            self.started_monotonic,
            planned_calls,
        )

    def enter_phase(self, state: CampaignState, phase: CampaignPhase) -> bool:
        tenant_id, campaign_id, job_id, created_by, _ = self._ids(state)
        with tenant_session(tenant_id) as session:
            return _touch_status(session, campaign_id, job_id, created_by, phase)

    def get_context(self, state: CampaignState) -> dict[str, Any]:
        tenant_id, _, job_id, _, _ = self._ids(state)
        with tenant_session(tenant_id) as session:
            return get_campaign_context(session, job_id)

    def plan(
        self, state: CampaignState, system_prompt: str, user_prompt: str, schema: dict[str, Any]
    ) -> PlanOutcome:
        tenant_id, campaign_id, job_id, created_by, _ = self._ids(state)
        model = os.environ["LLM_REASONING_MODEL"]
        if not usage.priced(model):
            with tenant_session(tenant_id) as session:
                fail_campaign(session, campaign_id, job_id, created_by, "UNPRICED_MODEL")
            return PlanOutcome("", [], [], 0, "FAILED", "UNPRICED_MODEL")

        t0 = time.monotonic()
        with tenant_session(tenant_id) as session:
            try:
                llm = llm_from_env(model, max_retries=0)
                with ai.llm_call(session, tenant_id):
                    result = llm.structured(
                        system_prompt,
                        user_prompt,
                        "campaign_plan",
                        schema,
                        temperature=0.0,
                    )
                usage_id = usage.record_id(
                    session, created_by, "AGENT", result.usage, "campaign", campaign_id
                )
            except TaskPredicate:
                raise
            except Exception as e:
                if is_transient_error(e):
                    code = ai.retry_transient_error(e)
                    fail_campaign(session, campaign_id, job_id, created_by, code)
                    return PlanOutcome("", [], [], 0, "FAILED", code)
                if isinstance(e, UnusableResponse):
                    usage.record_id(session, created_by, "AGENT", e.usage, "campaign", campaign_id)
                log.exception("campaign %s planning failed", campaign_id)
                fail_campaign(session, campaign_id, job_id, created_by, "PLAN_FAILED")
                return PlanOutcome("", [], [], 0, "FAILED", "PLAN_FAILED")

        duration_ms = round((time.monotonic() - t0) * 1000)
        raw_steps = result.data.get("steps") if isinstance(result.data, Mapping) else []
        rationale = (
            str(result.data.get("rationale", "")) if isinstance(result.data, Mapping) else ""
        )
        return PlanOutcome(
            rationale=rationale,
            steps=raw_steps if isinstance(raw_steps, list) else [],
            usage_entry_ids=[str(usage_id)],
            duration_ms=duration_ms,
        )

    def execute_tool(self, state: CampaignState, tool: str, *, target_count: int) -> ToolOutcome:
        tenant_id, campaign_id, job_id, created_by, cost_cap = self._ids(state)
        t0 = time.monotonic()
        if tool == "parse_job":
            summary, stop, err = _tool_parse_job(
                tenant_id, campaign_id, job_id, created_by, cost_cap, self.started_monotonic
            )
            return ToolOutcome(
                summary={**summary, "duration_ms": round((time.monotonic() - t0) * 1000)},
                stop_status=stop,
                error_code=err,
            )
        if tool == "parse_pending_cvs":
            summary, stop, err = _tool_parse_pending_cvs(
                tenant_id, campaign_id, job_id, created_by, cost_cap, self.started_monotonic
            )
            return ToolOutcome(
                summary={**summary, "duration_ms": round((time.monotonic() - t0) * 1000)},
                stop_status=stop,
                error_code=err,
            )
        if tool == "run_scoring":
            summary, stop, err, new_run_id = _tool_run_scoring(
                tenant_id, campaign_id, job_id, created_by, cost_cap, self.started_monotonic
            )
            return ToolOutcome(
                summary={**summary, "duration_ms": round((time.monotonic() - t0) * 1000)},
                stop_status=stop,
                error_code=err,
                scoring_run_id=new_run_id,
            )
        if tool == "rediscover_candidates":
            summary, candidates, qual_count, stop, err = _tool_rediscover_candidates(
                tenant_id,
                campaign_id,
                job_id,
                created_by,
                target_count,
                cost_cap,
                self.started_monotonic,
            )
            return ToolOutcome(
                summary={**summary, "duration_ms": round((time.monotonic() - t0) * 1000)},
                stop_status=stop,
                error_code=err,
                rediscovery_candidates=candidates,
                rediscovery_qualified_count=qual_count,
            )
        if tool == "simulate_criteria_change":
            summary, suggestions = _tool_simulate_criteria_change(tenant_id, job_id)
            return ToolOutcome(
                summary={**summary, "duration_ms": round((time.monotonic() - t0) * 1000)},
                what_if_suggestions=suggestions,
            )
        if tool == "draft_shortlist":
            summary, draft_ids, qual_count = _tool_draft_shortlist(tenant_id, job_id, target_count)
            return ToolOutcome(
                summary={**summary, "duration_ms": round((time.monotonic() - t0) * 1000)},
                draft_application_ids=draft_ids,
                qualified_count=qual_count,
            )
        if tool == "generate_interview_questions":
            summary, stop, err = _tool_generate_interview_questions(
                tenant_id,
                campaign_id,
                job_id,
                created_by,
                list(state["draft_shortlist_application_ids"]),
                cost_cap,
                self.started_monotonic,
            )
            return ToolOutcome(
                summary={**summary, "duration_ms": round((time.monotonic() - t0) * 1000)},
                stop_status=stop,
                error_code=err,
            )
        return ToolOutcome(summary={"status": "SKIPPED", "reason": "unknown_tool"})

    def record_event(
        self,
        state: CampaignState,
        event_type: CampaignEventType,
        payload: Mapping[str, Any],
        *,
        phase: CampaignPhase | None = None,
    ) -> None:
        tenant_id, campaign_id, job_id, created_by, _ = self._ids(state)
        with tenant_session(tenant_id) as session:
            _append_event(session, tenant_id, campaign_id, event_type, payload)
            if phase is not None:
                _publish_status(
                    session,
                    created_by,
                    job_id=job_id,
                    campaign_id=campaign_id,
                    campaign_status=phase,
                    event_type=event_type,
                )

    def record_reflection_count(self, state: CampaignState, reflection_count: int) -> None:
        tenant_id, campaign_id, _, _, _ = self._ids(state)
        with tenant_session(tenant_id) as session:
            session.execute(
                text(
                    "UPDATE campaigns SET reflection_count = :rc, updated_at = now() WHERE id = :id"
                ),
                {"id": campaign_id, "rc": reflection_count},
            )

    def finalize_checkpoint(
        self,
        state: CampaignState,
        *,
        draft_shortlist_application_ids: list[str],
        rediscovery_candidates: list[dict[str, Any]],
        what_if_suggestions: list[dict[str, Any]],
        qualified_count: int,
        reflection_count: int,
        escalation_code: str | None,
        escalation_reason: str | None,
    ) -> tuple[int, str | None]:
        tenant_id, campaign_id, job_id, created_by, _ = self._ids(state)
        with tenant_session(tenant_id) as session:
            current_status = session.scalar(
                text("SELECT status FROM campaigns WHERE id = :id FOR UPDATE"),
                {"id": campaign_id},
            )
            if current_status not in RUNNING_STATUSES:
                return 0, str(current_status)

            job = session.execute(
                text(
                    "SELECT title, level, criteria, weight_technical, weight_soft_skills,"
                    "  weight_experience"
                    " FROM jobs WHERE id = :job_id"
                ),
                {"job_id": job_id},
            ).one()
            job_weights = {
                "technical": float(job.weight_technical),
                "soft_skills": float(job.weight_soft_skills),
                "experience": float(job.weight_experience),
            }
            matched, _ = _load_matching_scored_applications(
                session, job_id, job.criteria, job.title, job.level, job_weights
            )

            # Replace any prior undecided proposals idempotently.
            session.execute(
                text(
                    "DELETE FROM campaign_proposals"
                    " WHERE campaign_id = :campaign_id AND accepted IS NULL"
                ),
                {"campaign_id": campaign_id},
            )
            shortlist_count = 0
            for rank, app_id_str in enumerate(draft_shortlist_application_ids, start=1):
                app_id = uuid.UUID(app_id_str)
                sr = matched.get(app_id)
                if sr is None:
                    continue
                qualified = is_qualified(
                    stage=sr.stage,
                    must_have_coverage=float(sr.must_have_coverage),
                    total=float(sr.total_score),
                )
                proposal_payload = {
                    "rank": rank,
                    "score_result_id": str(sr.score_result_id),
                    "scoring_run_id": str(sr.scoring_run_id),
                    "application_version": int(sr.application_version),
                    "total_score": float(sr.total_score),
                    "must_have_coverage": float(sr.must_have_coverage),
                    "qualified": qualified,
                }
                session.execute(
                    text(
                        "INSERT INTO campaign_proposals ("
                        "  tenant_id, campaign_id, kind, application_id, payload"
                        ") VALUES ("
                        "  :tenant_id, :campaign_id, 'SHORTLIST', :application_id,"
                        "  CAST(:payload AS jsonb)"
                        ")"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "campaign_id": campaign_id,
                        "application_id": app_id,
                        "payload": json.dumps(proposal_payload),
                    },
                )
                shortlist_count += 1

            rediscovery_count = 0
            for rank, cand in enumerate(rediscovery_candidates, start=1):
                cand_id = uuid.UUID(str(cand["candidate_id"]))
                rediscovery_payload = {
                    "rank": rank,
                    "cv_document_id": cand.get("cv_document_id"),
                    "rediscovery_score_id": cand.get("rediscovery_score_id"),
                    "similarity": float(cand.get("similarity", 0.0)),
                    "total_score": cand.get("total_score"),
                    "must_have_coverage": cand.get("must_have_coverage"),
                    "qualified": bool(cand.get("qualified", False)),
                }
                session.execute(
                    text(
                        "INSERT INTO campaign_proposals ("
                        "  tenant_id, campaign_id, kind, candidate_id, payload"
                        ") VALUES ("
                        "  :tenant_id, :campaign_id, 'REDISCOVERY', :candidate_id,"
                        "  CAST(:payload AS jsonb)"
                        ")"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "campaign_id": campaign_id,
                        "candidate_id": cand_id,
                        "payload": json.dumps(rediscovery_payload),
                    },
                )
                rediscovery_count += 1

            what_if_count = 0
            for rank, suggestion in enumerate(what_if_suggestions, start=1):
                what_if_payload = {"rank": rank, **dict(suggestion)}
                session.execute(
                    text(
                        "INSERT INTO campaign_proposals ("
                        "  tenant_id, campaign_id, kind, payload"
                        ") VALUES ("
                        "  :tenant_id, :campaign_id, 'WHAT_IF', CAST(:payload AS jsonb)"
                        ")"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "campaign_id": campaign_id,
                        "payload": json.dumps(what_if_payload, ensure_ascii=False),
                    },
                )
                what_if_count += 1

            proposal_count = shortlist_count + rediscovery_count + what_if_count
            session.execute(
                text(
                    "UPDATE campaigns"
                    " SET status = 'AWAITING_DECISION', checkpoint_at = now(),"
                    "  escalation_reason = :escalation_reason,"
                    "  reflection_count = :reflection_count, updated_at = now()"
                    " WHERE id = :id"
                ),
                {
                    "id": campaign_id,
                    "escalation_reason": escalation_reason,
                    "reflection_count": reflection_count,
                },
            )
            _append_event(
                session,
                tenant_id,
                campaign_id,
                "CHECKPOINT",
                {
                    "proposal_count": proposal_count,
                    "shortlist_count": shortlist_count,
                    "rediscovery_count": rediscovery_count,
                    "what_if_count": what_if_count,
                    "qualified_count": qualified_count,
                    "rediscovery_qualified_count": state["rediscovery_qualified_count"],
                    "target_count": state["target_count"],
                    "reflection_count": reflection_count,
                    "escalation": escalation_reason is not None,
                    "escalation_code": escalation_code,
                    "escalation_reason": escalation_reason,
                },
            )
            audit.record(
                session,
                actor_type="AGENT",
                actor_user_id=created_by,
                campaign_id=campaign_id,
                action="job.campaign_checkpoint_reached",
                entity_id=job_id,
                after={
                    "campaign_id": str(campaign_id),
                    "status": "AWAITING_DECISION",
                    "proposal_count": proposal_count,
                    "escalation": escalation_reason is not None,
                },
            )
            _publish_status(
                session,
                created_by,
                job_id=job_id,
                campaign_id=campaign_id,
                campaign_status="AWAITING_DECISION",
                escalation_reason=escalation_reason,
                event_type="CHECKPOINT",
            )
        return proposal_count, None

    def apply_decision(self, state: CampaignState, decision: Mapping[str, Any]) -> bool:
        tenant_id, campaign_id, job_id, _, _ = self._ids(state)
        try:
            _apply_decision_sync(tenant_id, campaign_id, job_id, decision)
        except _DecisionError as err:
            self.decision_error = err
            return False
        return True


def _apply_decision_sync(
    tenant_id: uuid.UUID,
    campaign_id: uuid.UUID,
    job_id: uuid.UUID,
    decision: Mapping[str, Any],
) -> None:
    """Apply an explicit Recruiter `APPROVE` or `REJECT` decision atomically under `USER`."""
    action = str(decision.get("decision", "")).upper()
    if action not in ("APPROVE", "REJECT"):
        raise _DecisionError(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unsupported decision")
    actor_user_id = uuid.UUID(str(decision["actor_user_id"]))
    ip = str(decision["ip"]) if decision.get("ip") else None

    with tenant_session(tenant_id) as session:
        # FOR NO KEY UPDATE is compatible with JobWriter's FOR KEY SHARE on the outer API
        # session while still waiting on any concurrent archive transition (LockedJob FOR UPDATE).
        job = session.execute(
            text(
                "SELECT id, status, criteria, criteria_confirmed_at,"
                "  weight_technical, weight_soft_skills, weight_experience"
                " FROM jobs WHERE id = :job_id FOR NO KEY UPDATE"
            ),
            {"job_id": job_id},
        ).one_or_none()
        if job is None:
            raise _DecisionError(status.HTTP_404_NOT_FOUND, "Job not found")
        if job.status == "ARCHIVED":
            raise _DecisionError(
                status.HTTP_409_CONFLICT,
                {"code": "JOB_ARCHIVED", "message": "An archived Job is read-only"},
            )

        camp = session.execute(
            text(
                "SELECT id, status, created_by FROM campaigns"
                " WHERE id = :campaign_id AND job_id = :job_id FOR UPDATE"
            ),
            {"campaign_id": campaign_id, "job_id": job_id},
        ).one_or_none()
        if camp is None:
            raise _DecisionError(status.HTTP_404_NOT_FOUND, "Campaign not found")
        if camp.status != "AWAITING_DECISION":
            raise _DecisionError(
                status.HTTP_409_CONFLICT,
                {
                    "code": "NOT_AWAITING_DECISION",
                    "message": "The Campaign is not awaiting a Recruiter Decision",
                },
            )

        proposals = session.execute(
            text(
                "SELECT id, kind, application_id, candidate_id, payload, accepted"
                " FROM campaign_proposals"
                " WHERE campaign_id = :campaign_id"
                " ORDER BY id ASC FOR UPDATE"
            ),
            {"campaign_id": campaign_id},
        ).all()

        if action == "REJECT":
            session.execute(
                text(
                    "UPDATE campaign_proposals SET accepted = false"
                    " WHERE campaign_id = :campaign_id AND accepted IS NULL"
                ),
                {"campaign_id": campaign_id},
            )
            session.execute(
                text(
                    "UPDATE campaigns SET status = 'REJECTED', decided_by = :user_id,"
                    "  finished_at = now(), updated_at = now()"
                    " WHERE id = :campaign_id"
                ),
                {"campaign_id": campaign_id, "user_id": actor_user_id},
            )
            _append_event(
                session,
                tenant_id,
                campaign_id,
                "DECISION",
                {"decision": "REJECT", "actor_user_id": str(actor_user_id)},
            )
            audit.record(
                session,
                actor_type="USER",
                actor_user_id=actor_user_id,
                campaign_id=campaign_id,
                action="job.campaign_rejected",
                entity_id=job_id,
                before={"status": "AWAITING_DECISION"},
                after={"campaign_id": str(campaign_id), "status": "REJECTED"},
                ip=ip,
            )
            for notify_user_id in {actor_user_id, camp.created_by}:
                _publish_status(
                    session,
                    notify_user_id,
                    job_id=job_id,
                    campaign_id=campaign_id,
                    campaign_status="REJECTED",
                    event_type="DECISION",
                )
            return

        # APPROVE: validate selected proposals (default: all SHORTLIST + REDISCOVERY).
        selectable = [p for p in proposals if p.kind in ("SHORTLIST", "REDISCOVERY")]
        selectable_ids = {p.id for p in selectable}
        raw_accepted = decision.get("accepted_proposal_ids")
        if raw_accepted is None:
            accepted_ids = set(selectable_ids)
        else:
            parsed_ids = [uuid.UUID(str(pid)) for pid in raw_accepted]
            if not set(parsed_ids).issubset(selectable_ids):
                raise _DecisionError(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    {
                        "code": "INVALID_PROPOSAL_IDS",
                        "message": "One or more proposal IDs do not belong to this Checkpoint",
                    },
                )
            accepted_ids = set(parsed_ids)

        # 1. Confirm Agent-parsed Job criteria if still unconfirmed (under Recruiter USER).
        criteria_confirmed = False
        if job.criteria is not None and job.criteria_confirmed_at is None:
            session.execute(
                text(
                    "UPDATE jobs SET criteria_confirmed_at = now(), criteria_verification = NULL,"
                    "  updated_at = now()"
                    " WHERE id = :job_id AND criteria IS NOT NULL AND criteria_confirmed_at IS NULL"
                ),
                {"job_id": job_id},
            )
            weights_pct = {
                "technical": round(float(job.weight_technical) * 100),
                "soft_skills": round(float(job.weight_soft_skills) * 100),
                "experience": round(float(job.weight_experience) * 100),
            }
            audit.record(
                session,
                actor_type="USER",
                actor_user_id=actor_user_id,
                campaign_id=campaign_id,
                action="job.criteria_confirmed",
                entity_id=job_id,
                before={"criteria_confirmed": False, "weights": weights_pct},
                after={"criteria_confirmed": True, "weights": weights_pct},
                ip=ip,
            )
            criteria_confirmed = True

        # 2. Move selected SHORTLIST Applications to SHORTLISTED (skip already SHORTLISTED).
        shortlist_expected_versions: dict[uuid.UUID, int | None] = {}
        for p in proposals:
            if p.kind == "SHORTLIST" and p.id in accepted_ids and p.application_id is not None:
                raw_ver = (
                    p.payload.get("application_version") if isinstance(p.payload, Mapping) else None
                )
                shortlist_expected_versions[p.application_id] = (
                    int(raw_ver) if isinstance(raw_ver, int) else None
                )
        shortlisted_count = 0
        already_shortlisted_count = 0
        if shortlist_expected_versions:
            unique_app_ids = list(shortlist_expected_versions)
            app_rows = session.execute(
                text(
                    "SELECT id, stage, version FROM applications"
                    " WHERE id = ANY(CAST(:ids AS uuid[])) AND job_id = :job_id"
                    " ORDER BY id FOR UPDATE"
                ),
                {"ids": unique_app_ids, "job_id": job_id},
            ).all()
            if len(app_rows) != len(unique_app_ids):
                raise _DecisionError(
                    status.HTTP_409_CONFLICT,
                    {
                        "code": "APPLICATION_NOT_FOUND",
                        "message": "One or more proposed Applications no longer exist",
                    },
                )
            for app_row in app_rows:
                if app_row.stage == "SHORTLISTED":
                    already_shortlisted_count += 1
                    continue
                if app_row.stage in ("HIRED", "REJECTED"):
                    raise _DecisionError(
                        status.HTTP_409_CONFLICT,
                        {
                            "code": "INVALID_STAGE_TRANSITION",
                            "message": f"Cannot move a {app_row.stage} Application to SHORTLISTED",
                        },
                    )
                expected_ver = shortlist_expected_versions[app_row.id]
                if expected_ver is not None and int(app_row.version) != expected_ver:
                    raise _DecisionError(
                        status.HTTP_409_CONFLICT,
                        {
                            "code": "STAGE_CONFLICT",
                            "message": (
                                "An Application changed stage since Checkpoint; review or revise"
                            ),
                        },
                    )
                moved = session.execute(
                    text(
                        "UPDATE applications SET stage = 'SHORTLISTED', version = version + 1,"
                        "  updated_at = now()"
                        " WHERE id = :id AND version = :version"
                        " RETURNING id, old.stage AS from_stage, stage, version"
                    ),
                    {"id": app_row.id, "version": app_row.version},
                ).one()
                session.execute(
                    text(
                        "INSERT INTO application_stage_history ("
                        "  tenant_id, application_id, from_stage, to_stage, changed_by, campaign_id"
                        ") VALUES ("
                        "  :tenant_id, :app_id, :from_stage, 'SHORTLISTED', :user_id, :campaign_id"
                        ")"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "app_id": moved.id,
                        "from_stage": moved.from_stage,
                        "user_id": actor_user_id,
                        "campaign_id": campaign_id,
                    },
                )
                audit.record(
                    session,
                    actor_type="USER",
                    actor_user_id=actor_user_id,
                    campaign_id=campaign_id,
                    action="application.stage_changed",
                    entity_id=moved.id,
                    before={"stage": moved.from_stage},
                    after={"stage": "SHORTLISTED"},
                    ip=ip,
                )
                shortlisted_count += 1

        # 3. Create SCREENING Applications (source=REDISCOVERY) & carry over rediscovery_scores.
        rediscovery_cand_ids = [
            p.candidate_id
            for p in proposals
            if p.kind == "REDISCOVERY" and p.id in accepted_ids and p.candidate_id is not None
        ]
        rediscovery_created: list[rediscovery.RediscoveryApplicationCreated] = []
        if rediscovery_cand_ids:
            unique_cand_ids = list(dict.fromkeys(rediscovery_cand_ids))
            existing_ids = list(
                session.scalars(
                    text(
                        "SELECT candidate_id FROM applications"
                        " WHERE job_id = :job_id AND candidate_id = ANY(CAST(:ids AS uuid[]))"
                    ),
                    {"job_id": job_id, "ids": unique_cand_ids},
                )
            )
            if existing_ids:
                raise _DecisionError(
                    status.HTTP_409_CONFLICT,
                    {
                        "code": "CANDIDATE_ALREADY_APPLIED",
                        "message": (
                            "One or more Candidates already have an Application for this Job"
                        ),
                    },
                )
            eligible_rows = session.execute(
                text(
                    "SELECT c.id AS candidate_id,"
                    "  ("
                    "    SELECT d.id FROM cv_documents d"
                    "    WHERE d.candidate_id = c.id AND d.parse_status = 'PARSED'"
                    "    ORDER BY d.created_at DESC, d.id DESC"
                    "    LIMIT 1"
                    "  ) AS cv_document_id"
                    " FROM candidates c"
                    " WHERE c.id = ANY(CAST(:ids AS uuid[]))"
                    f"  AND {rediscovery._TALENT_POOL_ELIGIBLE}"
                    " ORDER BY c.id FOR UPDATE OF c"
                ),
                {"ids": unique_cand_ids},
            ).all()
            cv_by_candidate = {
                row.candidate_id: row.cv_document_id
                for row in eligible_rows
                if row.cv_document_id is not None
            }
            if len(cv_by_candidate) != len(unique_cand_ids):
                raise _DecisionError(
                    status.HTTP_409_CONFLICT,
                    {
                        "code": "CANDIDATE_NOT_ELIGIBLE",
                        "message": "One or more Rediscovery Candidates are no longer eligible",
                    },
                )
            try:
                for cand_id in unique_cand_ids:
                    cv_id = cv_by_candidate[cand_id]
                    new_app_id: uuid.UUID = session.execute(
                        text(
                            "INSERT INTO applications ("
                            "  tenant_id, job_id, candidate_id, cv_document_id, source, stage"
                            ") VALUES ("
                            "  :tenant_id, :job_id, :candidate_id, :cv_id,"
                            "  'REDISCOVERY', 'SCREENING'"
                            ") RETURNING id"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "job_id": job_id,
                            "candidate_id": cand_id,
                            "cv_id": cv_id,
                        },
                    ).scalar_one()
                    session.execute(
                        text(
                            "INSERT INTO application_stage_history ("
                            "  tenant_id, application_id, from_stage, to_stage,"
                            "  changed_by, campaign_id"
                            ") VALUES ("
                            "  :tenant_id, :app_id, NULL, 'SCREENING', :user_id, :campaign_id"
                            ")"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "app_id": new_app_id,
                            "user_id": actor_user_id,
                            "campaign_id": campaign_id,
                        },
                    )
                    audit.record(
                        session,
                        actor_type="USER",
                        actor_user_id=actor_user_id,
                        campaign_id=campaign_id,
                        action="application.created",
                        entity_id=new_app_id,
                        after={
                            "source": "REDISCOVERY",
                            "candidate_id": str(cand_id),
                            "cv_document_id": str(cv_id),
                            "stage": "SCREENING",
                        },
                        ip=ip,
                    )
                    rediscovery_created.append(
                        rediscovery.RediscoveryApplicationCreated(
                            application_id=new_app_id,
                            candidate_id=cand_id,
                            cv_document_id=cv_id,
                            source="REDISCOVERY",
                            stage="SCREENING",
                        )
                    )
            except IntegrityError as exc:
                raise _DecisionError(
                    status.HTTP_409_CONFLICT,
                    {
                        "code": "CANDIDATE_ALREADY_APPLIED",
                        "message": (
                            "One or more Candidates already have an Application for this Job"
                        ),
                    },
                ) from exc

            session.execute(
                text(
                    "UPDATE candidates SET last_activity_at = now()"
                    " WHERE id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": unique_cand_ids},
            )
            rediscovery.carry_over_rediscovery_scores_sync(
                session,
                tenant_id,
                job_id,
                actor_user_id,
                rediscovery_created,
                campaign_id=campaign_id,
            )

        # 4. Mark proposal outcomes, finalize Campaign APPROVED, event, Audit Log, and SSE.
        session.execute(
            text(
                "UPDATE campaign_proposals"
                " SET accepted = (id = ANY(CAST(:accepted_ids AS uuid[])))"
                " WHERE campaign_id = :campaign_id"
            ),
            {"campaign_id": campaign_id, "accepted_ids": list(accepted_ids)},
        )
        session.execute(
            text(
                "UPDATE campaigns SET status = 'APPROVED', decided_by = :user_id,"
                "  finished_at = now(), updated_at = now()"
                " WHERE id = :campaign_id"
            ),
            {"campaign_id": campaign_id, "user_id": actor_user_id},
        )
        _append_event(
            session,
            tenant_id,
            campaign_id,
            "DECISION",
            {
                "decision": "APPROVE",
                "actor_user_id": str(actor_user_id),
                "accepted_proposal_count": len(accepted_ids),
                "shortlisted_count": shortlisted_count,
                "already_shortlisted_count": already_shortlisted_count,
                "rediscovery_added_count": len(rediscovery_created),
                "criteria_confirmed": criteria_confirmed,
            },
        )
        audit.record(
            session,
            actor_type="USER",
            actor_user_id=actor_user_id,
            campaign_id=campaign_id,
            action="job.campaign_approved",
            entity_id=job_id,
            before={"status": "AWAITING_DECISION"},
            after={
                "campaign_id": str(campaign_id),
                "status": "APPROVED",
                "accepted_proposal_count": len(accepted_ids),
                "shortlisted_count": shortlisted_count,
                "rediscovery_added_count": len(rediscovery_created),
                "criteria_confirmed": criteria_confirmed,
            },
            ip=ip,
        )
        for notify_user_id in {actor_user_id, camp.created_by}:
            _publish_status(
                session,
                notify_user_id,
                job_id=job_id,
                campaign_id=campaign_id,
                campaign_status="APPROVED",
                event_type="DECISION",
            )


def _resume_terminal_decision_sync(
    tenant_id: uuid.UUID,
    campaign_id: uuid.UUID,
    job_id: uuid.UUID,
    decision_payload: Mapping[str, Any],
) -> None:
    """Resume the LangGraph PostgreSQL checkpoint via `Command(resume=...)` for APPROVE/REJECT."""
    backend = _PostgresCampaignBackend(time.monotonic())
    builder = build_campaign_graph(backend)
    config: dict[str, Any] = {"configurable": {"thread_id": str(campaign_id)}}
    with PostgresSaver.from_conn_string(_psycopg_conn_string()) as checkpointer:
        graph: Any = builder.compile(checkpointer=checkpointer)
        existing = graph.get_state(config)
        if existing.interrupts:
            graph.invoke(Command(resume=dict(decision_payload)), config=config)
            if backend.decision_error is not None:
                raise backend.decision_error
        else:
            _apply_decision_sync(tenant_id, campaign_id, job_id, decision_payload)


def expire_stale_checkpoints(session: Session) -> int:
    """Expire `AWAITING_DECISION` Campaigns older than `CHECKPOINT_TTL` (14 days) as `REJECTED`.

    Runs inside `sweep.tenant` (`@tenant_task`, Forced RLS). Never modifies ATS recruitment tables.
    """
    tenant_id: uuid.UUID = session.info["tenant_id"]
    rows = session.execute(
        text(
            "SELECT id, job_id, created_by FROM campaigns"
            " WHERE status = 'AWAITING_DECISION'"
            "  AND checkpoint_at IS NOT NULL"
            "  AND checkpoint_at < now() - :ttl"
            " FOR UPDATE SKIP LOCKED"
        ),
        {"ttl": CHECKPOINT_TTL},
    ).all()
    for camp in rows:
        session.execute(
            text(
                "UPDATE campaign_proposals SET accepted = false"
                " WHERE campaign_id = :campaign_id AND accepted IS NULL"
            ),
            {"campaign_id": camp.id},
        )
        session.execute(
            text(
                "UPDATE campaigns SET status = 'REJECTED', finished_at = now(), updated_at = now()"
                " WHERE id = :campaign_id"
            ),
            {"campaign_id": camp.id},
        )
        _append_event(
            session,
            tenant_id,
            camp.id,
            "DECISION",
            {
                "decision": "REJECT",
                "reason": "CHECKPOINT_EXPIRED",
                "expired_after_days": CHECKPOINT_TTL.days,
            },
        )
        audit.record(
            session,
            actor_type="SYSTEM",
            campaign_id=camp.id,
            action="job.campaign_expired",
            entity_id=camp.job_id,
            before={"status": "AWAITING_DECISION"},
            after={
                "campaign_id": str(camp.id),
                "status": "REJECTED",
                "reason": "CHECKPOINT_EXPIRED",
            },
        )
        _publish_status(
            session,
            camp.created_by,
            job_id=camp.job_id,
            campaign_id=camp.id,
            campaign_status="REJECTED",
            event_type="DECISION",
        )
    return len(rows)


def _build_campaign_graph(started_monotonic: float) -> Any:
    return build_campaign_graph(_PostgresCampaignBackend(started_monotonic))


# ---------------------------------------------------------------------------
# Celery task on queue `agent`
# ---------------------------------------------------------------------------


def _invoke_campaign_graph(
    tenant_id: uuid.UUID,
    session: Session,
    campaign_id: str,
    *,
    decision: Mapping[str, Any] | None = None,
) -> None:
    """Shared worker body for `run_campaign` and `resume_campaign` on queue `agent`."""
    cid = uuid.UUID(campaign_id)
    row = session.execute(
        text(
            "SELECT id, job_id, brief, target_count, status, reflection_count, revision_count,"
            "  cost_cap_usd, created_by"
            " FROM campaigns WHERE id = :id"
        ),
        {"id": cid},
    ).one_or_none()
    if row is None or row.status not in RUNNING_STATUSES:
        return  # already finished, at Checkpoint, or redelivered after cancel

    # End the outer @tenant_task read-only transaction before graph execution so it never sits
    # idle-in-transaction while graph nodes run their own short tenant_session transactions.
    session.rollback()

    started_monotonic = time.monotonic()
    initial_state = initial_campaign_state(
        tenant_id=str(tenant_id),
        campaign_id=str(row.id),
        job_id=str(row.job_id),
        created_by=str(row.created_by),
        brief=row.brief,
        target_count=int(row.target_count),
        cost_cap_usd=str(row.cost_cap_usd),
        reflection_count=int(row.reflection_count),
        revision_count=int(row.revision_count),
    )

    builder = _build_campaign_graph(started_monotonic)
    config: dict[str, Any] = {"configurable": {"thread_id": str(row.id)}}
    with PostgresSaver.from_conn_string(_psycopg_conn_string()) as checkpointer:
        graph: Any = builder.compile(checkpointer=checkpointer)
        existing = graph.get_state(config)
        if existing.interrupts:
            resume_payload = (
                dict(decision)
                if decision is not None
                else {
                    "decision": "REVISE",
                    "brief": row.brief,
                    "revision_count": int(row.revision_count),
                }
            )
            graph.invoke(Command(resume=resume_payload), config=config)
        elif existing.next:
            graph.invoke(None, config=config)
        else:
            graph.invoke(initial_state, config=config)


@tenant_task(
    name="campaigns.run_campaign",
    queue="agent",
    max_retries=len(ai.RETRY_BACKOFF_SECONDS),
)
def run_campaign(tenant_id: uuid.UUID, session: Session, campaign_id: str) -> None:
    """Execute a Campaign's Plan/Act/Reflect StateGraph up to Checkpoint on queue `agent`."""
    _invoke_campaign_graph(tenant_id, session, campaign_id)


@tenant_task(
    name="campaigns.resume_campaign",
    queue="agent",
    max_retries=len(ai.RETRY_BACKOFF_SECONDS),
)
def resume_campaign(
    tenant_id: uuid.UUID,
    session: Session,
    campaign_id: str,
    decision_json: str,
) -> None:
    """Resume a Campaign from its PostgreSQL LangGraph checkpoint via `Command(resume=...)`."""
    _invoke_campaign_graph(tenant_id, session, campaign_id, decision=json.loads(decision_json))


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------


async def _load_campaign_detail(
    db: AsyncSession,
    job_id: uuid.UUID,
    campaign_id: uuid.UUID | None,
    *,
    include_contact: bool,
) -> CampaignDetail:
    if campaign_id is None:
        camp = (
            await db.execute(
                text(
                    "SELECT id, job_id, brief, target_count, status, escalation_reason,"
                    "  error_code, reflection_count, revision_count, cost_cap_usd, created_by,"
                    "  decided_by, created_at, checkpoint_at, finished_at, updated_at"
                    " FROM campaigns WHERE job_id = :job_id"
                    " ORDER BY created_at DESC, id DESC LIMIT 1"
                ),
                {"job_id": job_id},
            )
        ).one_or_none()
    else:
        camp = (
            await db.execute(
                text(
                    "SELECT id, job_id, brief, target_count, status, escalation_reason,"
                    "  error_code, reflection_count, revision_count, cost_cap_usd, created_by,"
                    "  decided_by, created_at, checkpoint_at, finished_at, updated_at"
                    " FROM campaigns WHERE job_id = :job_id AND id = :campaign_id"
                ),
                {"job_id": job_id, "campaign_id": campaign_id},
            )
        ).one_or_none()
    if camp is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")

    total_cost = await _campaign_cost_async(db, camp.id)
    event_rows = (
        await db.execute(
            text(
                "SELECT id, seq, type, payload, created_at"
                " FROM campaign_events WHERE campaign_id = :campaign_id"
                " ORDER BY seq ASC"
            ),
            {"campaign_id": camp.id},
        )
    ).all()
    proposal_rows = (
        await db.execute(
            text(
                "SELECT id, kind, application_id, candidate_id, payload, accepted, created_at"
                " FROM campaign_proposals WHERE campaign_id = :campaign_id"
                " ORDER BY id ASC"
            ),
            {"campaign_id": camp.id},
        )
    ).all()

    shortlist_sr_ids = [
        uuid.UUID(str(p.payload["score_result_id"]))
        for p in proposal_rows
        if p.kind == "SHORTLIST"
        and isinstance(p.payload, Mapping)
        and p.payload.get("score_result_id")
    ]
    sr_by_id: dict[uuid.UUID, Any] = {}
    if shortlist_sr_ids:
        sr_rows = (
            await db.execute(
                text(
                    "SELECT s.id AS score_result_id, s.scoring_run_id, s.application_id,"
                    "  a.candidate_id, c.full_name, c.email, c.phone, a.stage,"
                    "  s.technical_score, s.soft_skills_score, s.experience_score, s.total_score,"
                    "  s.must_have_coverage, s.must_have_detail, s.experience_detail,"
                    "  s.rubric_grades, s.fit_gap_report, s.grounding_rate,"
                    "  CASE WHEN jsonb_typeof(d.blind_profile->'anomalies') = 'array'"
                    "    THEN d.blind_profile->'anomalies'"
                    "    ELSE CAST('[]' AS jsonb) END AS anomalies,"
                    "  CASE WHEN q.id IS NULL THEN NULL ELSE jsonb_build_object("
                    "    'status', q.status, 'model', q.model, 'prompt_version', q.prompt_version,"
                    "    'created_at', q.created_at, 'error_code', q.error_code,"
                    "    'questions', q.questions"
                    "  ) END AS interview_questions"
                    " FROM score_results s"
                    " JOIN applications a ON a.id = s.application_id"
                    " JOIN candidates c ON c.id = a.candidate_id"
                    " JOIN cv_documents d ON d.id = s.cv_document_id"
                    " LEFT JOIN interview_question_sets q ON q.score_result_id = s.id"
                    " WHERE s.id = ANY(:ids)"
                ),
                {"ids": shortlist_sr_ids},
            )
        ).all()
        sr_by_id = {row.score_result_id: row for row in sr_rows}

    rediscovery_cand_ids = [
        p.candidate_id
        for p in proposal_rows
        if p.kind == "REDISCOVERY" and p.candidate_id is not None
    ]
    rs_by_candidate: dict[uuid.UUID, Any] = {}
    if rediscovery_cand_ids:
        rs_rows = (
            await db.execute(
                text(
                    "SELECT c.id AS candidate_id, c.full_name, c.email, c.phone,"
                    "  rs.cv_document_id, d.file_name,"
                    "  rs.technical_score, rs.soft_skills_score, rs.experience_score,"
                    "  rs.total_score, rs.must_have_coverage, rs.must_have_detail,"
                    "  rs.experience_detail, rs.rubric_grades, rs.fit_gap_report,"
                    "  rs.grounding_rate,"
                    "  CASE WHEN jsonb_typeof(d.blind_profile->'anomalies') = 'array'"
                    "    THEN d.blind_profile->'anomalies'"
                    "    ELSE CAST('[]' AS jsonb) END AS anomalies"
                    " FROM candidates c"
                    " LEFT JOIN rediscovery_scores rs"
                    "   ON rs.job_id = :job_id AND rs.candidate_id = c.id"
                    " LEFT JOIN cv_documents d ON d.id = rs.cv_document_id"
                    " WHERE c.id = ANY(:ids)"
                ),
                {"job_id": job_id, "ids": rediscovery_cand_ids},
            )
        ).all()
        rs_by_candidate = {row.candidate_id: row for row in rs_rows}

    proposals: list[CampaignProposalOut] = []
    for p in proposal_rows:
        shortlist: ShortlistProposalDetailsWithContact | ShortlistProposalDetails | None = None
        rediscovery_detail: (
            RediscoveryProposalDetailsWithContact | RediscoveryProposalDetails | None
        ) = None
        what_if_detail: WhatIfProposalDetails | None = None

        if p.kind == "SHORTLIST" and isinstance(p.payload, Mapping):
            sr_id_raw = p.payload.get("score_result_id")
            sr_row = sr_by_id.get(uuid.UUID(str(sr_id_raw))) if sr_id_raw else None
            if sr_row is not None:
                base_fields: dict[str, Any] = {
                    "application_id": sr_row.application_id,
                    "candidate_id": sr_row.candidate_id,
                    "full_name": sr_row.full_name,
                    "stage": sr_row.stage,
                    "rank": int(p.payload.get("rank", 0)),
                    "qualified": bool(p.payload.get("qualified", False)),
                    "scoring_run_id": sr_row.scoring_run_id,
                    "technical_score": (
                        float(sr_row.technical_score)
                        if sr_row.technical_score is not None
                        else None
                    ),
                    "soft_skills_score": (
                        float(sr_row.soft_skills_score)
                        if sr_row.soft_skills_score is not None
                        else None
                    ),
                    "experience_score": (
                        float(sr_row.experience_score)
                        if sr_row.experience_score is not None
                        else None
                    ),
                    "total_score": (
                        float(sr_row.total_score) if sr_row.total_score is not None else None
                    ),
                    "must_have_coverage": (
                        float(sr_row.must_have_coverage)
                        if sr_row.must_have_coverage is not None
                        else None
                    ),
                    "must_have_detail": sr_row.must_have_detail,
                    "experience_detail": sr_row.experience_detail,
                    "rubric_grades": sr_row.rubric_grades,
                    "fit_gap_report": sr_row.fit_gap_report,
                    "grounding_rate": (
                        float(sr_row.grounding_rate) if sr_row.grounding_rate is not None else None
                    ),
                    "anomalies": list(sr_row.anomalies or []),
                    "interview_questions": (
                        scoring_runs.InterviewQuestionSetOut.model_validate(
                            sr_row.interview_questions
                        )
                        if sr_row.interview_questions is not None
                        else None
                    ),
                }
                if include_contact:
                    shortlist = ShortlistProposalDetailsWithContact(
                        **base_fields, email=sr_row.email, phone=sr_row.phone
                    )
                else:
                    shortlist = ShortlistProposalDetails(**base_fields)
        elif (
            p.kind == "REDISCOVERY"
            and p.candidate_id is not None
            and isinstance(p.payload, Mapping)
        ):
            rs_row = rs_by_candidate.get(p.candidate_id)
            if rs_row is not None:
                rd_base: dict[str, Any] = {
                    "candidate_id": rs_row.candidate_id,
                    "cv_document_id": rs_row.cv_document_id,
                    "full_name": rs_row.full_name,
                    "file_name": rs_row.file_name,
                    "rank": int(p.payload.get("rank", 0)),
                    "similarity": float(p.payload.get("similarity", 0.0)),
                    "qualified": bool(p.payload.get("qualified", False)),
                    "technical_score": (
                        float(rs_row.technical_score)
                        if rs_row.technical_score is not None
                        else None
                    ),
                    "soft_skills_score": (
                        float(rs_row.soft_skills_score)
                        if rs_row.soft_skills_score is not None
                        else None
                    ),
                    "experience_score": (
                        float(rs_row.experience_score)
                        if rs_row.experience_score is not None
                        else None
                    ),
                    "total_score": (
                        float(rs_row.total_score) if rs_row.total_score is not None else None
                    ),
                    "must_have_coverage": (
                        float(rs_row.must_have_coverage)
                        if rs_row.must_have_coverage is not None
                        else None
                    ),
                    "must_have_detail": rs_row.must_have_detail,
                    "experience_detail": rs_row.experience_detail,
                    "rubric_grades": rs_row.rubric_grades,
                    "fit_gap_report": rs_row.fit_gap_report,
                    "grounding_rate": (
                        float(rs_row.grounding_rate) if rs_row.grounding_rate is not None else None
                    ),
                    "anomalies": list(rs_row.anomalies or []),
                }
                if include_contact:
                    rediscovery_detail = RediscoveryProposalDetailsWithContact(
                        **rd_base, email=rs_row.email, phone=rs_row.phone
                    )
                else:
                    rediscovery_detail = RediscoveryProposalDetails(**rd_base)
        elif p.kind == "WHAT_IF" and isinstance(p.payload, Mapping):
            what_if_detail = WhatIfProposalDetails.model_validate(
                {
                    "rank": int(p.payload.get("rank", 0)),
                    "kind": p.payload.get("kind"),
                    "demoted_skills": list(p.payload.get("demoted_skills") or []),
                    "weights_before": p.payload.get("weights_before"),
                    "weights": p.payload.get("weights"),
                    "qualified_before": int(p.payload.get("qualified_before", 0)),
                    "qualified_after": int(p.payload.get("qualified_after", 0)),
                    "gain": int(p.payload.get("gain", 0)),
                    "newly_qualified_application_ids": list(
                        p.payload.get("newly_qualified_application_ids") or []
                    ),
                }
            )

        proposals.append(
            CampaignProposalOut(
                id=p.id,
                kind=p.kind,
                application_id=p.application_id,
                candidate_id=p.candidate_id,
                payload=dict(p.payload),
                accepted=p.accepted,
                created_at=p.created_at,
                shortlist=shortlist,
                rediscovery=rediscovery_detail,
                what_if=what_if_detail,
            )
        )

    return CampaignDetail(
        id=camp.id,
        job_id=camp.job_id,
        brief=camp.brief,
        target_count=int(camp.target_count),
        status=camp.status,
        escalation_reason=camp.escalation_reason,
        error_code=camp.error_code,
        reflection_count=int(camp.reflection_count),
        revision_count=int(camp.revision_count),
        cost_cap_usd=float(camp.cost_cap_usd),
        total_cost_usd=float(total_cost),
        created_by=camp.created_by,
        decided_by=camp.decided_by,
        created_at=camp.created_at,
        checkpoint_at=camp.checkpoint_at,
        finished_at=camp.finished_at,
        updated_at=camp.updated_at,
        events=[CampaignEventOut(**row._mapping) for row in event_rows],
        proposals=proposals,
    )


async def _check_pre_enqueue_budget(db: AsyncSession, job_id: uuid.UUID) -> None:
    """Verify configured models and monthly AI Budget before queueing a Campaign turn."""
    job_meta = (
        await db.execute(
            text(
                "SELECT criteria IS NULL AS needs_parse,"
                "  (SELECT count(DISTINCT d.id) FROM applications a"
                "    JOIN cv_documents d ON d.id = a.cv_document_id"
                "    WHERE a.job_id = :job_id AND a.stage NOT IN ('HIRED', 'REJECTED')"
                "      AND d.parse_status = 'PENDING') AS pending_cvs"
                " FROM jobs WHERE id = :job_id"
            ),
            {"job_id": job_id},
        )
    ).one()
    _validate_models_configured(
        require_extraction=bool(job_meta.needs_parse or (job_meta.pending_cvs or 0) > 0)
    )
    planned_calls: dict[usage.FeatureName, int] = {"AGENT": 1}
    if job_meta.needs_parse:
        planned_calls["JOB_PARSE"] = 1
    if (job_meta.pending_cvs or 0) > 0:
        planned_calls["CV_PARSE"] = int(job_meta.pending_cvs)
    await usage.check_budget(db, planned_calls)


@router.post("/{job_id}/campaigns", status_code=status.HTTP_202_ACCEPTED)
async def create_campaign(
    job_id: uuid.UUID,
    body: CreateCampaignRequest,
    auth: LockedJob,
) -> CampaignCreated:
    """Start a new Smart Recruitment Agent Campaign on an unarchived Job (FR-A0)."""
    active_exists = await auth.db.scalar(
        text(
            "SELECT EXISTS ("
            "  SELECT 1 FROM campaigns"
            "  WHERE job_id = :job_id"
            "    AND status IN ('PLANNING', 'EXECUTING', 'REFLECTING', 'AWAITING_DECISION')"
            ")"
        ),
        {"job_id": job_id},
    )
    if active_exists:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"code": "CAMPAIGN_ALREADY_ACTIVE", "message": "An active Campaign already exists"},
        )

    await _check_pre_enqueue_budget(auth.db, job_id)

    try:
        campaign_id: uuid.UUID = (
            await auth.db.execute(
                text(
                    "INSERT INTO campaigns ("
                    "  tenant_id, job_id, brief, target_count, status, cost_cap_usd,"
                    "  attempts, enqueued_at, created_by"
                    ") VALUES ("
                    "  :tenant_id, :job_id, :brief, :target_count, 'PLANNING', :cost_cap_usd,"
                    "  1, now(), :user_id"
                    ") RETURNING id"
                ),
                {
                    "tenant_id": auth.tenant_id,
                    "job_id": job_id,
                    "brief": body.brief,
                    "target_count": body.target_count,
                    "cost_cap_usd": body.cost_cap_usd,
                    "user_id": auth.user_id,
                },
            )
        ).scalar_one()
    except IntegrityError as e:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"code": "CAMPAIGN_ALREADY_ACTIVE", "message": "An active Campaign already exists"},
        ) from e

    await audit.arecord(
        auth.db,
        actor_type="USER",
        actor_user_id=auth.user_id,
        campaign_id=campaign_id,
        action="job.campaign_started",
        entity_id=job_id,
        after={
            "campaign_id": str(campaign_id),
            "target_count": body.target_count,
            "cost_cap_usd": float(body.cost_cap_usd),
        },
        ip=auth.ip,
    )
    outbox.enqueue_after_commit(auth.db, run_campaign, (str(auth.tenant_id), str(campaign_id)))
    return CampaignCreated(id=campaign_id, status="PLANNING")


@router.get("/{job_id}/campaigns")
async def list_campaigns(job_id: uuid.UUID, auth: JobReader) -> list[CampaignSummary]:
    """List Campaigns for a Job newest-first so Recruiters and Reviewers can inspect history."""
    rows = (
        await auth.db.execute(
            text(
                "SELECT c.id, c.job_id, c.brief, c.target_count, c.status, c.escalation_reason,"
                "  c.error_code, c.reflection_count, c.revision_count, c.cost_cap_usd,"
                "  c.created_by, c.decided_by, c.created_at, c.checkpoint_at, c.finished_at,"
                "  c.updated_at,"
                "  COALESCE(("
                "    SELECT SUM(u.cost_usd) FROM ai_usage_entries u"
                "    WHERE (u.ref_type = 'campaign' AND u.ref_id = c.id)"
                "      OR ("
                "        u.ref_type = 'score_result'"
                "        AND u.ref_id IN ("
                "          SELECT s.id FROM score_results s"
                "          JOIN scoring_runs r ON r.id = s.scoring_run_id"
                "          WHERE r.campaign_id = c.id"
                "        )"
                "      )"
                "      OR u.id IN ("
                "        SELECT DISTINCT (u_id)::uuid"
                "        FROM campaign_events e,"
                "          jsonb_array_elements_text("
                "            COALESCE(e.payload->'usage_entry_ids', CAST('[]' AS jsonb))"
                "          ) AS u_id"
                "        WHERE e.campaign_id = c.id"
                "      )"
                "  ), 0) AS total_cost_usd"
                " FROM campaigns c"
                " WHERE c.job_id = :job_id"
                " ORDER BY c.created_at DESC, c.id DESC"
                " LIMIT :limit"
            ),
            {"job_id": job_id, "limit": MAX_CAMPAIGN_HISTORY},
        )
    ).all()
    return [
        CampaignSummary(
            id=row.id,
            job_id=row.job_id,
            brief=row.brief,
            target_count=int(row.target_count),
            status=row.status,
            escalation_reason=row.escalation_reason,
            error_code=row.error_code,
            reflection_count=int(row.reflection_count),
            revision_count=int(row.revision_count),
            cost_cap_usd=float(row.cost_cap_usd),
            total_cost_usd=float(row.total_cost_usd or 0),
            created_by=row.created_by,
            decided_by=row.decided_by,
            created_at=row.created_at,
            checkpoint_at=row.checkpoint_at,
            finished_at=row.finished_at,
            updated_at=row.updated_at,
        )
        for row in rows
    ]


@router.get("/{job_id}/campaigns/latest")
async def get_latest_campaign(job_id: uuid.UUID, auth: JobReader) -> CampaignDetail:
    """Return the Job's newest Campaign with events, cost, and proposals."""
    return await _load_campaign_detail(
        auth.db, job_id, None, include_contact=(auth.role in MANAGERS)
    )


@router.get("/{job_id}/campaigns/{campaign_id}")
async def get_campaign(
    job_id: uuid.UUID, campaign_id: uuid.UUID, auth: JobReader
) -> CampaignDetail:
    """Return one Campaign of a Job with events, cost, and proposals."""
    return await _load_campaign_detail(
        auth.db, job_id, campaign_id, include_contact=(auth.role in MANAGERS)
    )


@router.post("/{job_id}/campaigns/{campaign_id}/cancel")
async def cancel_campaign(
    job_id: uuid.UUID, campaign_id: uuid.UUID, auth: LockedJob
) -> CampaignDetail:
    """Cancel an active Campaign without changing any ATS recruitment data."""
    row = (
        await auth.db.execute(
            text(
                "SELECT id, status, created_by FROM campaigns"
                " WHERE id = :campaign_id AND job_id = :job_id FOR UPDATE"
            ),
            {"campaign_id": campaign_id, "job_id": job_id},
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")
    if row.status not in ACTIVE_STATUSES:
        raise HTTPException(status.HTTP_409_CONFLICT, "The Campaign has already finished")

    await auth.db.execute(
        text(
            "UPDATE campaigns SET status = 'CANCELLED', finished_at = now(), updated_at = now()"
            " WHERE id = :id"
        ),
        {"id": campaign_id},
    )
    await audit.arecord(
        auth.db,
        actor_type="USER",
        actor_user_id=auth.user_id,
        campaign_id=campaign_id,
        action="job.campaign_cancelled",
        entity_id=job_id,
        before={"status": row.status},
        after={"campaign_id": str(campaign_id), "status": "CANCELLED"},
        ip=auth.ip,
    )
    for notify_user_id in {auth.user_id, row.created_by}:
        _publish_status(
            auth.db.sync_session,
            notify_user_id,
            job_id=job_id,
            campaign_id=campaign_id,
            campaign_status="CANCELLED",
        )
    return await _load_campaign_detail(auth.db, job_id, campaign_id, include_contact=True)


@router.post("/{job_id}/campaigns/{campaign_id}/decision")
async def decide_campaign(
    job_id: uuid.UUID,
    campaign_id: uuid.UUID,
    body: CampaignDecisionRequest,
    auth: JobWriter,
) -> CampaignDetail:
    """Submit a Recruiter Decision (`APPROVE` / `REVISE` / `REJECT`) at a Campaign Checkpoint."""
    if body.decision == "REVISE":
        camp = (
            await auth.db.execute(
                text(
                    "SELECT id, brief, status, revision_count, created_by FROM campaigns"
                    " WHERE id = :campaign_id AND job_id = :job_id FOR UPDATE"
                ),
                {"campaign_id": campaign_id, "job_id": job_id},
            )
        ).one_or_none()
        if camp is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")
        if camp.status != "AWAITING_DECISION":
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {
                    "code": "NOT_AWAITING_DECISION",
                    "message": "The Campaign is not awaiting a Recruiter Decision",
                },
            )
        if int(camp.revision_count) >= MAX_REVISE_ROUNDS:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {
                    "code": "MAX_REVISIONS_REACHED",
                    "message": f"Reached the maximum of {MAX_REVISE_ROUNDS} REVISE rounds",
                },
            )

        await _check_pre_enqueue_budget(auth.db, job_id)

        next_brief = body.brief if body.brief is not None else str(camp.brief)
        brief_updated = body.brief is not None and body.brief != str(camp.brief)
        next_revision = int(camp.revision_count) + 1

        await auth.db.execute(
            text(
                "DELETE FROM campaign_proposals"
                " WHERE campaign_id = :campaign_id AND accepted IS NULL"
            ),
            {"campaign_id": campaign_id},
        )
        await auth.db.execute(
            text(
                "UPDATE campaigns"
                " SET brief = :brief, status = 'PLANNING', revision_count = :rev,"
                "  reflection_count = 0, escalation_reason = NULL, error_code = NULL,"
                "  checkpoint_at = NULL, attempts = 1, enqueued_at = now(), updated_at = now()"
                " WHERE id = :campaign_id"
            ),
            {"campaign_id": campaign_id, "brief": next_brief, "rev": next_revision},
        )
        seq = await auth.db.scalar(
            text("SELECT coalesce(max(seq), 0) + 1 FROM campaign_events WHERE campaign_id = :id"),
            {"id": campaign_id},
        )
        assert seq is not None
        await auth.db.execute(
            text(
                "INSERT INTO campaign_events (tenant_id, campaign_id, seq, type, payload)"
                " VALUES (:tenant_id, :campaign_id, :seq, 'DECISION', CAST(:payload AS jsonb))"
            ),
            {
                "tenant_id": auth.tenant_id,
                "campaign_id": campaign_id,
                "seq": int(seq),
                "payload": json.dumps(
                    {
                        "decision": "REVISE",
                        "actor_user_id": str(auth.user_id),
                        "revision_count": next_revision,
                        "brief_updated": brief_updated,
                    }
                ),
            },
        )
        await audit.arecord(
            auth.db,
            actor_type="USER",
            actor_user_id=auth.user_id,
            campaign_id=campaign_id,
            action="job.campaign_revised",
            entity_id=job_id,
            before={"status": "AWAITING_DECISION", "revision_count": int(camp.revision_count)},
            after={
                "campaign_id": str(campaign_id),
                "status": "PLANNING",
                "revision_count": next_revision,
            },
            ip=auth.ip,
        )
        for notify_user_id in {auth.user_id, camp.created_by}:
            _publish_status(
                auth.db.sync_session,
                notify_user_id,
                job_id=job_id,
                campaign_id=campaign_id,
                campaign_status="PLANNING",
                event_type="DECISION",
            )
        resume_payload: dict[str, Any] = {
            "decision": "REVISE",
            "actor_user_id": str(auth.user_id),
            "brief": next_brief,
            "revision_count": next_revision,
        }
        outbox.enqueue_after_commit(
            auth.db,
            resume_campaign,
            (str(auth.tenant_id), str(campaign_id), json.dumps(resume_payload)),
        )
        return await _load_campaign_detail(auth.db, job_id, campaign_id, include_contact=True)

    # APPROVE / REJECT: JobWriter already verified non-ARCHIVED under FOR KEY SHARE;
    # resume the PostgreSQL LangGraph checkpoint via `Command(resume=...)` atomically.
    camp_status = await auth.db.scalar(
        text("SELECT status FROM campaigns WHERE id = :campaign_id AND job_id = :job_id"),
        {"campaign_id": campaign_id, "job_id": job_id},
    )
    if camp_status is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")
    if camp_status != "AWAITING_DECISION":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "code": "NOT_AWAITING_DECISION",
                "message": "The Campaign is not awaiting a Recruiter Decision",
            },
        )

    decision_payload: dict[str, Any] = {
        "decision": body.decision,
        "actor_user_id": str(auth.user_id),
        "accepted_proposal_ids": (
            [str(pid) for pid in body.accepted_proposal_ids]
            if body.accepted_proposal_ids is not None
            else None
        ),
        "ip": auth.ip,
    }
    try:
        await asyncio.to_thread(
            _resume_terminal_decision_sync,
            auth.tenant_id,
            campaign_id,
            job_id,
            decision_payload,
        )
    except _DecisionError as err:
        raise HTTPException(err.status_code, err.detail) from err

    return await _load_campaign_detail(auth.db, job_id, campaign_id, include_contact=True)
