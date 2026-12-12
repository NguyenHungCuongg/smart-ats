"""Talent Rediscovery: Job/CV embeddings, Talent Pool vector search, Top K deep scoring, and adding
to Job (FR-A1.6, FR-A1.3).

Domain service functions (`arediscover_candidates` / `astart_rediscovery_scoring` for FastAPI,
`rediscover_candidates` / `start_rediscovery_scoring` for Celery workers and the Smart Recruitment
Agent's `rediscover_candidates` tool) run under PostgreSQL Forced RLS (SAD §5.5, ADR-0005,
NFR-PERF-07). Rediscovery and Top K deep scoring never create Applications or send Candidate
communication on their own; only the Recruiter's explicit selection endpoint creates Applications
(`source = 'REDISCOVERY'`, `stage = 'SCREENING'`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app import ai, audit, events, outbox, scoring_runs, usage
from app.jobs import JobManager, LockedJob
from app.worker import tenant_task
from smart_ats_scoring.embedding import (
    DIMENSIONS,
    TextEmbedding,
    cv_embedding_text,
    embed_text,
    embedder_from_env,
    job_embedding_text,
    threshold,
)
from smart_ats_scoring.llm import is_transient_error, llm_from_env
from smart_ats_scoring.scoring import PROMPT_VERSION, RUBRIC_VERSION

log = logging.getLogger(__name__)

# FR-A1.6: Top 50 Candidates from Talent Pool per Job; Top K deep scoring defaults to 20 (1..50).
MAX_REDISCOVERY_CANDIDATES = 50
DEFAULT_REDISCOVERY_SCORE_TOP_K = 20
_REDISCOVERY_SCORE_RETRYABLE_ERRORS: frozenset[str] = ai.RETRYABLE_ERRORS | {"STUCK"}

router = APIRouter(prefix="/api/jobs")


class RediscoveryScore(BaseModel):
    status: Literal["PENDING", "SCORED", "FAILED"]
    cv_document_id: uuid.UUID
    model: str
    embedding_model: str
    prompt_version: str
    rubric_version: str
    technical_score: float | None
    soft_skills_score: float | None
    experience_score: float | None
    total_score: float | None
    must_have_coverage: float | None
    must_have_detail: dict[str, Any] | None
    experience_detail: dict[str, Any] | None
    rubric_grades: dict[str, Any] | None
    fit_gap_report: dict[str, Any] | None
    grounding_rate: float | None
    error_code: str | None
    created_at: datetime
    updated_at: datetime


class RediscoveryCandidate(BaseModel):
    candidate_id: uuid.UUID
    full_name: str | None
    email: str | None
    cv_document_id: uuid.UUID
    file_name: str
    last_activity_at: datetime
    similarity: float
    anomalies: list[str] = []
    score: RediscoveryScore | None = None
    stale_score: bool = False


class RediscoveryResponse(BaseModel):
    embedding_model: str
    scoring_running: bool = False
    candidates: list[RediscoveryCandidate]


def _validate_unique_candidate_ids(value: list[uuid.UUID]) -> list[uuid.UUID]:
    if not (1 <= len(value) <= MAX_REDISCOVERY_CANDIDATES):
        raise ValueError(f"Choose between 1 and {MAX_REDISCOVERY_CANDIDATES} Candidates")
    if len(set(value)) != len(value):
        raise ValueError("Duplicate candidate_ids are not allowed")
    return value


class ScoreRediscoveryRequest(BaseModel):
    top_k: int = DEFAULT_REDISCOVERY_SCORE_TOP_K
    candidate_ids: list[uuid.UUID] | None = None

    @field_validator("top_k")
    @classmethod
    def _validate_top_k(cls, value: int) -> int:
        if not (1 <= value <= MAX_REDISCOVERY_CANDIDATES):
            raise ValueError(f"top_k must be between 1 and {MAX_REDISCOVERY_CANDIDATES}")
        return value

    @field_validator("candidate_ids")
    @classmethod
    def _validate_candidate_ids(cls, value: list[uuid.UUID] | None) -> list[uuid.UUID] | None:
        if value is None:
            return None
        return _validate_unique_candidate_ids(value)


class RediscoveryScoringQueued(BaseModel):
    job_id: uuid.UUID
    candidate_ids: list[uuid.UUID]


class AddCandidatesRequest(BaseModel):
    candidate_ids: list[uuid.UUID]

    @field_validator("candidate_ids")
    @classmethod
    def _validate_candidate_ids(cls, value: list[uuid.UUID]) -> list[uuid.UUID]:
        return _validate_unique_candidate_ids(value)


class RediscoveryApplicationCreated(BaseModel):
    application_id: uuid.UUID
    candidate_id: uuid.UUID
    cv_document_id: uuid.UUID
    source: Literal["REDISCOVERY"]
    stage: Literal["SCREENING"]


class AddCandidatesResponse(BaseModel):
    created: list[RediscoveryApplicationCreated]


def format_vector(vector: Sequence[float]) -> str:
    """Format a 1536-dim float sequence as a PostgreSQL pgvector literal."""
    if len(vector) != DIMENSIONS:
        raise ValueError(f"expected {DIMENSIONS} dimensions, got {len(vector)}")
    parts: list[str] = []
    for value in vector:
        num = float(value)
        if not math.isfinite(num):
            raise ValueError("embedding vector contains non-finite value")
        parts.append(repr(num))
    return "[" + ",".join(parts) + "]"


def configured_embedding_model() -> str | None:
    """Return the configured EMBEDDING_MODEL when set and priced in the ledger, else None."""
    model = os.environ.get("EMBEDDING_MODEL", "").strip()
    if not model or not usage.priced(model):
        return None
    return model


def embed_blind_profile(
    session: Session, tenant_id: uuid.UUID, blind_profile: Mapping[str, Any]
) -> tuple[str, str, TextEmbedding] | None:
    """Embed a CV's Blind Profile when EMBEDDING_MODEL is configured and priced.

    Returns `(vector_literal, embedding_model, TextEmbedding)` or `None` when embedding is skipped
    (no configured/priced model, uncalibrated threshold, or empty text). Runs inside `ai.llm_call`.
    """
    model = configured_embedding_model()
    if model is None:
        return None
    embed_input = cv_embedding_text(blind_profile)
    if not embed_input:
        return None
    try:
        embedder = embedder_from_env(model, max_retries=0)
    except LookupError:
        log.warning("skipping CV embedding: model %s is not calibrated", model)
        return None
    with ai.llm_call(session, tenant_id):
        embedded = embed_text(embed_input, embedder)
    return format_vector(embedded.vector), model, embedded


_SELECT_JOB_SQL = (
    "SELECT id, title, level, status, criteria, criteria_confirmed_at,"
    "  criteria_embedding::text AS criteria_embedding_text, criteria_embedding_model"
    " FROM jobs WHERE id = :job_id"
)
_SELECT_JOB_FOR_EMBEDDING = text(_SELECT_JOB_SQL)
_SELECT_JOB_FOR_SCORING_LOCKED = text(f"{_SELECT_JOB_SQL} FOR UPDATE")

_UPDATE_JOB_EMBEDDING = text(
    "UPDATE jobs SET criteria_embedding = CAST(:embedding AS vector),"
    "  criteria_embedding_model = :model WHERE id = :job_id"
)

_HAS_PENDING_REDISCOVERY_SCORES = text(
    "SELECT EXISTS ("
    "  SELECT 1 FROM rediscovery_scores WHERE job_id = :job_id AND status = 'PENDING'"
    ")"
)

_TALENT_POOL_ELIGIBLE = (
    "c.anonymized_at IS NULL"
    "  AND c.last_activity_at >= now() - make_interval("
    "    months => (SELECT retention_months FROM tenants)"
    "  )"
    "  AND c.consent_source IN ('PUBLIC_APPLY_CONSENT', 'RECRUITER_ATTESTED')"
    "  AND c.consent_at IS NOT NULL"
)

_ELIGIBLE_CV_WHERE = (
    "d.parse_status = 'PARSED'"
    "  AND d.embedding IS NOT NULL"
    "  AND d.embedding_model = :embedding_model"
    "  AND NOT EXISTS ("
    "    SELECT 1 FROM cv_documents d2"
    "    WHERE d2.candidate_id = d.candidate_id"
    "      AND d2.parse_status = 'PARSED'"
    "      AND (d2.created_at, d2.id) > (d.created_at, d.id)"
    "  )"
    f"  AND {_TALENT_POOL_ELIGIBLE}"
    "  AND NOT EXISTS ("
    "    SELECT 1 FROM applications a"
    "    WHERE a.job_id = :job_id AND a.candidate_id = c.id"
    "  )"
)

_HAS_ELIGIBLE_CANDIDATES = text(
    "SELECT EXISTS ("
    "  SELECT 1 FROM cv_documents d JOIN candidates c ON c.id = d.candidate_id"
    f"  WHERE {_ELIGIBLE_CV_WHERE}"
    ")"
)

# Pure HNSW vector-similarity Top K selection for deep scoring, so newly added high-similarity
# Talent Pool Candidates are never hidden behind previously SCORED rows.
_TOP_K_SIMILARITY_QUERY = text(
    "SELECT c.id AS candidate_id, d.id AS cv_document_id"
    " FROM cv_documents d"
    " JOIN candidates c ON c.id = d.candidate_id"
    f" WHERE {_ELIGIBLE_CV_WHERE}"
    " ORDER BY d.embedding <=> CAST(:job_embedding AS vector) ASC"
    " LIMIT :limit"
)

_ELIGIBLE_BY_CANDIDATE_IDS_QUERY = text(
    "SELECT c.id AS candidate_id, d.id AS cv_document_id"
    " FROM cv_documents d"
    " JOIN candidates c ON c.id = d.candidate_id"
    f" WHERE {_ELIGIBLE_CV_WHERE}"
    "  AND c.id = ANY(CAST(:candidate_ids AS uuid[]))"
)

# SAD §5.5, ADR-0005, NFR-PERF-07: `top_matches` runs one HNSW-indexed SQL query under Forced RLS
# (`hnsw.iterative_scan = strict_order`), then LEFT JOINs at most 50 rows with `rediscovery_scores`
# and re-ranks SCORED Candidates ahead of unscored/PENDING/FAILED ones.
_REDISCOVERY_QUERY = text(
    "WITH top_matches AS MATERIALIZED ("
    "  SELECT"
    "    c.id AS candidate_id,"
    "    c.full_name,"
    "    c.email,"
    "    d.id AS cv_document_id,"
    "    d.file_name,"
    "    c.last_activity_at,"
    "    CASE WHEN jsonb_typeof(d.blind_profile->'anomalies') = 'array'"
    "      THEN d.blind_profile->'anomalies' ELSE CAST('[]' AS jsonb) END AS anomalies,"
    "    (1 - (d.embedding <=> CAST(:job_embedding AS vector))) AS similarity"
    "  FROM cv_documents d"
    "  JOIN candidates c ON c.id = d.candidate_id"
    f"  WHERE {_ELIGIBLE_CV_WHERE}"
    "  ORDER BY d.embedding <=> CAST(:job_embedding AS vector) ASC"
    f"  LIMIT {MAX_REDISCOVERY_CANDIDATES}"
    ")"
    " SELECT"
    "  t.candidate_id,"
    "  t.full_name,"
    "  t.email,"
    "  t.cv_document_id,"
    "  t.file_name,"
    "  t.last_activity_at,"
    "  t.anomalies,"
    "  t.similarity,"
    "  rs.id AS score_id,"
    "  rs.status AS score_status,"
    "  rs.cv_document_id AS scored_cv_document_id,"
    "  rs.model AS score_model,"
    "  rs.embedding_model AS score_embedding_model,"
    "  rs.prompt_version AS score_prompt_version,"
    "  rs.rubric_version AS score_rubric_version,"
    "  rs.technical_score,"
    "  rs.soft_skills_score,"
    "  rs.experience_score,"
    "  rs.total_score,"
    "  rs.must_have_coverage,"
    "  rs.must_have_detail,"
    "  rs.experience_detail,"
    "  rs.rubric_grades,"
    "  rs.fit_gap_report,"
    "  rs.grounding_rate,"
    "  rs.error_code AS score_error_code,"
    "  rs.created_at AS score_created_at,"
    "  rs.updated_at AS score_updated_at"
    " FROM top_matches t"
    " LEFT JOIN rediscovery_scores rs"
    "   ON rs.job_id = :job_id AND rs.candidate_id = t.candidate_id"
    " ORDER BY"
    "  CASE WHEN rs.status = 'SCORED' THEN 0 ELSE 1 END ASC,"
    "  CASE WHEN rs.status = 'SCORED' THEN rs.total_score END DESC NULLS LAST,"
    "  t.similarity DESC,"
    "  t.candidate_id ASC"
    " LIMIT :limit"
)

_UPSERT_REDISCOVERY_SCORES = text(
    "INSERT INTO rediscovery_scores ("
    "  tenant_id, job_id, candidate_id, cv_document_id, status,"
    "  weights, criteria_snapshot, model, embedding_model,"
    "  prompt_version, rubric_version,"
    "  technical_score, soft_skills_score, experience_score,"
    "  must_have_coverage, must_have_detail, experience_detail,"
    "  total_score, rubric_grades, fit_gap_report, grounding_rate,"
    "  error_code, attempts, enqueued_at, created_by, created_at, updated_at"
    ")"
    " SELECT"
    "  j.tenant_id, j.id, t.candidate_id, t.cv_document_id, 'PENDING',"
    "  jsonb_build_object("
    "    'technical', j.weight_technical,"
    "    'soft_skills', j.weight_soft_skills,"
    "    'experience', j.weight_experience"
    "  ),"
    "  j.criteria || jsonb_build_object('title', j.title, 'level', j.level),"
    "  :model, :embedding_model, :prompt_version, :rubric_version,"
    "  NULL, NULL, NULL,"
    "  NULL, NULL, NULL,"
    "  NULL, NULL, NULL, NULL,"
    "  NULL, 1, now(), :user_id, now(), now()"
    " FROM jobs j"
    " CROSS JOIN unnest("
    "  CAST(:candidate_ids AS uuid[]),"
    "  CAST(:cv_document_ids AS uuid[])"
    " ) AS t(candidate_id, cv_document_id)"
    " WHERE j.id = :job_id"
    " ON CONFLICT (job_id, candidate_id) DO UPDATE SET"
    "  cv_document_id = EXCLUDED.cv_document_id,"
    "  status = 'PENDING',"
    "  weights = EXCLUDED.weights,"
    "  criteria_snapshot = EXCLUDED.criteria_snapshot,"
    "  model = EXCLUDED.model,"
    "  embedding_model = EXCLUDED.embedding_model,"
    "  prompt_version = EXCLUDED.prompt_version,"
    "  rubric_version = EXCLUDED.rubric_version,"
    "  technical_score = NULL,"
    "  soft_skills_score = NULL,"
    "  experience_score = NULL,"
    "  must_have_coverage = NULL,"
    "  must_have_detail = NULL,"
    "  experience_detail = NULL,"
    "  total_score = NULL,"
    "  rubric_grades = NULL,"
    "  fit_gap_report = NULL,"
    "  grounding_rate = NULL,"
    "  error_code = NULL,"
    "  attempts = 1,"
    "  enqueued_at = now(),"
    "  created_by = EXCLUDED.created_by,"
    "  created_at = now(),"
    "  updated_at = now()"
)

_SELECT_REDISCOVERY_SCORE_BY_ID = text(
    "SELECT status, cv_document_id, model, embedding_model, prompt_version, rubric_version,"
    "  technical_score, soft_skills_score, experience_score, total_score,"
    "  must_have_coverage, must_have_detail, experience_detail, rubric_grades,"
    "  fit_gap_report, grounding_rate, error_code, created_at, updated_at"
    " FROM rediscovery_scores WHERE id = :id"
)


def _require_embedding_model() -> str:
    model = configured_embedding_model()
    if model is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The embedding model is not configured or has no price in the ledger",
        )
    return model


def _validate_scoring_models(model: str, embedding_model: str) -> tuple[str, str]:
    if not (model and embedding_model and usage.priced(model) and usage.priced(embedding_model)):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The AI model has no price in the ledger"
        )
    if threshold(embedding_model) is None:
        log.error("no similarity threshold for model %s in THRESHOLDS", embedding_model)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The embedding model has no similarity threshold"
        )
    return model, embedding_model


def _require_scoring_models() -> tuple[str, str]:
    return _validate_scoring_models(
        os.environ.get("LLM_REASONING_MODEL", "").strip(),
        os.environ.get("EMBEDDING_MODEL", "").strip(),
    )


def _validate_job_for_scoring(
    job: Any,
    has_pending: bool,
    top_k: int,
    candidate_ids: Sequence[uuid.UUID] | None = None,
) -> tuple[str, str]:
    if not (1 <= top_k <= MAX_REDISCOVERY_CANDIDATES):
        raise ValueError(f"top_k must be between 1 and {MAX_REDISCOVERY_CANDIDATES}")
    if candidate_ids is not None:
        _validate_unique_candidate_ids(list(candidate_ids))
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    if job.status == "ARCHIVED":
        raise HTTPException(status.HTTP_409_CONFLICT, "An archived Job is read-only")
    if job.criteria_confirmed_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Confirm the Job's criteria first")
    if has_pending:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Rediscovery scoring is already running for this Job"
        )
    return _require_scoring_models()


def _needs_job_embedding(job: Any, embedding_model: str) -> bool:
    return bool(
        job is not None
        and (job.criteria_embedding_text is None or job.criteria_embedding_model != embedding_model)
    )


def _select_scoring_targets_error(
    rows: Sequence[Any], candidate_ids: Sequence[uuid.UUID] | None
) -> None:
    if candidate_ids is not None:
        if len(rows) != len(candidate_ids):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "One or more Candidates are not found or not eligible in the Talent Pool",
            )
    elif not rows:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The Job has no eligible Talent Pool Candidates to score"
        )


def _scoring_audit_after(
    queued_ids: Sequence[uuid.UUID],
    top_k: int,
    candidate_ids: Sequence[uuid.UUID] | None,
) -> dict[str, Any]:
    if candidate_ids is None:
        return {"top_k": top_k, "candidate_count": len(queued_ids)}
    return {"candidate_count": len(queued_ids)}


def _upsert_score_params(
    job_id: uuid.UUID,
    rows: Sequence[Any],
    model: str,
    embedding_model: str,
    user_id: uuid.UUID,
) -> tuple[list[uuid.UUID], dict[str, Any]]:
    candidate_ids = [row.candidate_id for row in rows]
    cv_document_ids = [row.cv_document_id for row in rows]
    return candidate_ids, {
        "job_id": job_id,
        "candidate_ids": candidate_ids,
        "cv_document_ids": cv_document_ids,
        "model": model,
        "embedding_model": embedding_model,
        "prompt_version": PROMPT_VERSION,
        "rubric_version": RUBRIC_VERSION,
        "user_id": user_id,
    }


def _validate_job_and_model(job: Any) -> tuple[str, str | None]:
    """Validate Job eligibility and return `(embedding_model, cached_vector_or_none)`."""
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    if job.criteria_confirmed_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Confirm the Job's criteria first")
    embedding_model = _require_embedding_model()
    if job.criteria_embedding_text is not None and job.criteria_embedding_model == embedding_model:
        return embedding_model, str(job.criteria_embedding_text)
    if job.status == "ARCHIVED":
        raise HTTPException(status.HTTP_409_CONFLICT, "An archived Job is read-only")
    return embedding_model, None


def _job_criteria_text(job: Any) -> str:
    criteria = {**(job.criteria or {}), "title": job.title, "level": job.level}
    embed_input = job_embedding_text(criteria)
    if not embed_input:
        raise HTTPException(status.HTTP_409_CONFLICT, "Job criteria are empty")
    return embed_input


def _map_score(row: Any) -> RediscoveryScore | None:
    if row.score_id is None:
        return None
    return RediscoveryScore(
        status=row.score_status,
        cv_document_id=row.scored_cv_document_id,
        model=row.score_model,
        embedding_model=row.score_embedding_model,
        prompt_version=row.score_prompt_version,
        rubric_version=row.score_rubric_version,
        technical_score=row.technical_score,
        soft_skills_score=row.soft_skills_score,
        experience_score=row.experience_score,
        total_score=row.total_score,
        must_have_coverage=row.must_have_coverage,
        must_have_detail=row.must_have_detail,
        experience_detail=row.experience_detail,
        rubric_grades=row.rubric_grades,
        fit_gap_report=row.fit_gap_report,
        grounding_rate=row.grounding_rate,
        error_code=row.score_error_code,
        created_at=row.score_created_at,
        updated_at=row.score_updated_at,
    )


def _map_candidates(rows: Any) -> list[RediscoveryCandidate]:
    return [
        RediscoveryCandidate(
            candidate_id=row.candidate_id,
            full_name=row.full_name,
            email=row.email,
            cv_document_id=row.cv_document_id,
            file_name=row.file_name,
            last_activity_at=row.last_activity_at,
            similarity=round(float(row.similarity), 4),
            anomalies=list(row.anomalies or []),
            score=_map_score(row),
            stale_score=(
                row.score_id is not None and row.scored_cv_document_id != row.cv_document_id
            ),
        )
        for row in rows
    ]


async def _ensure_job_embedding_async(
    db: AsyncSession, job: Any, job_id: uuid.UUID, user_id: uuid.UUID | None
) -> tuple[str, str]:
    embedding_model, cached_vector = _validate_job_and_model(job)
    if cached_vector is not None:
        return embedding_model, cached_vector
    embed_input = _job_criteria_text(job)
    await usage.check_budget(db, {"EMBEDDING": 1})
    try:
        embedder = embedder_from_env(embedding_model, max_retries=0)
    except LookupError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The embedding model has no similarity threshold",
        ) from exc
    tenant_id = db.info["tenant_id"]
    try:
        async with ai.async_llm_call(db, tenant_id):
            embedded = await asyncio.to_thread(embed_text, embed_input, embedder)
    except HTTPException:
        raise
    except Exception as exc:
        if is_transient_error(exc):
            log.warning("transient error embedding criteria for job %s: %s", job_id, type(exc))
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "The AI service is temporarily unavailable",
            ) from exc
        raise
    vector_literal = format_vector(embedded.vector)
    await db.execute(
        _UPDATE_JOB_EMBEDDING,
        {"job_id": job_id, "embedding": vector_literal, "model": embedding_model},
    )
    await usage.arecord(db, user_id, "EMBEDDING", embedded.usage, "job", job_id)
    return embedding_model, vector_literal


def _ensure_job_embedding_sync(
    session: Session,
    tenant_id: uuid.UUID,
    job: Any,
    job_id: uuid.UUID,
    user_id: uuid.UUID | None,
) -> tuple[str, str]:
    embedding_model, cached_vector = _validate_job_and_model(job)
    if cached_vector is not None:
        return embedding_model, cached_vector
    embed_input = _job_criteria_text(job)
    usage.check_budget_sync(session, {"EMBEDDING": 1})
    try:
        embedder = embedder_from_env(embedding_model, max_retries=0)
    except LookupError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The embedding model has no similarity threshold",
        ) from exc
    with ai.llm_call(session, tenant_id):
        embedded = embed_text(embed_input, embedder)
    vector_literal = format_vector(embedded.vector)
    session.execute(
        _UPDATE_JOB_EMBEDDING,
        {"job_id": job_id, "embedding": vector_literal, "model": embedding_model},
    )
    usage.record(session, user_id, "EMBEDDING", embedded.usage, "job", job_id)
    return embedding_model, vector_literal


async def arediscover_candidates(
    db: AsyncSession,
    job_id: uuid.UUID,
    user_id: uuid.UUID | None,
    *,
    limit: int = MAX_REDISCOVERY_CANDIDATES,
) -> RediscoveryResponse:
    """Async Talent Rediscovery domain service for REST API routes."""
    bounded_limit = max(1, min(limit, MAX_REDISCOVERY_CANDIDATES))
    job = (await db.execute(_SELECT_JOB_FOR_EMBEDDING, {"job_id": job_id})).one_or_none()
    embedding_model, vector_literal = await _ensure_job_embedding_async(db, job, job_id, user_id)

    await db.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
    rows = (
        await db.execute(
            _REDISCOVERY_QUERY,
            {
                "job_id": job_id,
                "job_embedding": vector_literal,
                "embedding_model": embedding_model,
                "limit": bounded_limit,
            },
        )
    ).all()
    scoring_running = bool(await db.scalar(_HAS_PENDING_REDISCOVERY_SCORES, {"job_id": job_id}))
    return RediscoveryResponse(
        embedding_model=embedding_model,
        scoring_running=scoring_running,
        candidates=_map_candidates(rows),
    )


def rediscover_candidates(
    session: Session,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    user_id: uuid.UUID | None,
    *,
    limit: int = MAX_REDISCOVERY_CANDIDATES,
) -> RediscoveryResponse:
    """Sync Talent Rediscovery service for Celery workers and Agent `rediscover_candidates`."""
    bounded_limit = max(1, min(limit, MAX_REDISCOVERY_CANDIDATES))
    job = session.execute(_SELECT_JOB_FOR_EMBEDDING, {"job_id": job_id}).one_or_none()
    embedding_model, vector_literal = _ensure_job_embedding_sync(
        session, tenant_id, job, job_id, user_id
    )

    session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
    rows = session.execute(
        _REDISCOVERY_QUERY,
        {
            "job_id": job_id,
            "job_embedding": vector_literal,
            "embedding_model": embedding_model,
            "limit": bounded_limit,
        },
    ).all()
    scoring_running = bool(session.scalar(_HAS_PENDING_REDISCOVERY_SCORES, {"job_id": job_id}))
    return RediscoveryResponse(
        embedding_model=embedding_model,
        scoring_running=scoring_running,
        candidates=_map_candidates(rows),
    )


async def astart_rediscovery_scoring(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    top_k: int = DEFAULT_REDISCOVERY_SCORE_TOP_K,
    candidate_ids: Sequence[uuid.UUID] | None = None,
    actor_type: Literal["USER", "AGENT"] = "USER",
    ip: str | None = None,
) -> RediscoveryScoringQueued:
    """Queue 3-axis deep scoring (FR-A1.3) for Top K or chosen Rediscovery Candidates (async)."""
    job = (await db.execute(_SELECT_JOB_FOR_EMBEDDING, {"job_id": job_id})).one_or_none()
    has_pending = bool(await db.scalar(_HAS_PENDING_REDISCOVERY_SCORES, {"job_id": job_id}))
    model, embedding_model = _validate_job_for_scoring(job, has_pending, top_k, candidate_ids)
    if candidate_ids is None and not await db.scalar(
        _HAS_ELIGIBLE_CANDIDATES, {"job_id": job_id, "embedding_model": embedding_model}
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The Job has no eligible Talent Pool Candidates to score"
        )
    if candidate_ids is None:
        if _needs_job_embedding(job, embedding_model):
            await usage.check_budget(db, {"SCORING": 1, "EMBEDDING": 2})
        _, vector_literal = await _ensure_job_embedding_async(db, job, job_id, user_id)
        await db.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
        rows = (
            await db.execute(
                _TOP_K_SIMILARITY_QUERY,
                {
                    "job_id": job_id,
                    "job_embedding": vector_literal,
                    "embedding_model": embedding_model,
                    "limit": top_k,
                },
            )
        ).all()
    else:
        rows = (
            await db.execute(
                _ELIGIBLE_BY_CANDIDATE_IDS_QUERY,
                {
                    "job_id": job_id,
                    "embedding_model": embedding_model,
                    "candidate_ids": list(candidate_ids),
                },
            )
        ).all()
    _select_scoring_targets_error(rows, candidate_ids)
    await usage.check_budget(db, {"SCORING": len(rows), "EMBEDDING": len(rows)})

    queued_ids, params = _upsert_score_params(job_id, rows, model, embedding_model, user_id)
    await db.execute(_UPSERT_REDISCOVERY_SCORES, params)
    await audit.arecord(
        db,
        actor_type=actor_type,
        actor_user_id=user_id,
        action="job.rediscovery_scoring_started",
        entity_id=job_id,
        after=_scoring_audit_after(queued_ids, top_k, candidate_ids),
        ip=ip,
    )
    outbox.enqueue_after_commit(
        db,
        score_candidate,
        *[(str(tenant_id), str(job_id), str(cid)) for cid in queued_ids],
    )
    return RediscoveryScoringQueued(job_id=job_id, candidate_ids=queued_ids)


def start_rediscovery_scoring(
    session: Session,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    top_k: int = DEFAULT_REDISCOVERY_SCORE_TOP_K,
    candidate_ids: Sequence[uuid.UUID] | None = None,
    actor_type: Literal["USER", "AGENT"] = "USER",
) -> RediscoveryScoringQueued:
    """Sync domain service for Agent's `rediscover_candidates` tool to trigger Top K scoring."""
    job = session.execute(_SELECT_JOB_FOR_SCORING_LOCKED, {"job_id": job_id}).one_or_none()
    has_pending = bool(session.scalar(_HAS_PENDING_REDISCOVERY_SCORES, {"job_id": job_id}))
    model, embedding_model = _validate_job_for_scoring(job, has_pending, top_k, candidate_ids)
    if candidate_ids is None and not session.scalar(
        _HAS_ELIGIBLE_CANDIDATES, {"job_id": job_id, "embedding_model": embedding_model}
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The Job has no eligible Talent Pool Candidates to score"
        )
    if candidate_ids is None:
        if _needs_job_embedding(job, embedding_model):
            usage.check_budget_sync(session, {"SCORING": 1, "EMBEDDING": 2})
        _, vector_literal = _ensure_job_embedding_sync(session, tenant_id, job, job_id, user_id)
        session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
        rows = session.execute(
            _TOP_K_SIMILARITY_QUERY,
            {
                "job_id": job_id,
                "job_embedding": vector_literal,
                "embedding_model": embedding_model,
                "limit": top_k,
            },
        ).all()
    else:
        rows = session.execute(
            _ELIGIBLE_BY_CANDIDATE_IDS_QUERY,
            {
                "job_id": job_id,
                "embedding_model": embedding_model,
                "candidate_ids": list(candidate_ids),
            },
        ).all()
    _select_scoring_targets_error(rows, candidate_ids)
    usage.check_budget_sync(session, {"SCORING": len(rows), "EMBEDDING": len(rows)})

    queued_ids, params = _upsert_score_params(job_id, rows, model, embedding_model, user_id)
    session.execute(_UPSERT_REDISCOVERY_SCORES, params)
    audit.record(
        session,
        actor_type=actor_type,
        actor_user_id=user_id,
        action="job.rediscovery_scoring_started",
        entity_id=job_id,
        after=_scoring_audit_after(queued_ids, top_k, candidate_ids),
    )
    outbox.enqueue_after_commit(
        session,
        score_candidate,
        *[(str(tenant_id), str(job_id), str(cid)) for cid in queued_ids],
    )
    return RediscoveryScoringQueued(job_id=job_id, candidate_ids=queued_ids)


@router.get("/{job_id}/rediscovery")
async def get_rediscovery(job_id: uuid.UUID, auth: JobManager) -> RediscoveryResponse:
    """Top 50 matching Talent Pool Candidates for a confirmed Job, re-ranked by deep score.

    Never creates Applications or sends Candidate emails (FR-A1.6).
    """
    return await arediscover_candidates(auth.db, job_id, auth.user_id)


@router.post("/{job_id}/rediscovery/score", status_code=status.HTTP_202_ACCEPTED)
async def score_rediscovery(
    job_id: uuid.UUID,
    auth: LockedJob,
    body: ScoreRediscoveryRequest | None = None,
) -> RediscoveryScoringQueued:
    """Queue 3-axis deep scoring (FR-A1.3) for Top K or chosen Rediscovery Candidates."""
    top_k = body.top_k if body is not None else DEFAULT_REDISCOVERY_SCORE_TOP_K
    candidate_ids = body.candidate_ids if body is not None else None
    return await astart_rediscovery_scoring(
        auth.db,
        auth.tenant_id,
        job_id,
        auth.user_id,
        top_k=top_k,
        candidate_ids=candidate_ids,
        actor_type="USER",
        ip=auth.ip,
    )


@router.post(
    "/{job_id}/rediscovery/scores/{candidate_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_rediscovery_score(
    job_id: uuid.UUID, candidate_id: uuid.UUID, auth: LockedJob
) -> RediscoveryScore:
    """Re-enqueue one failed Rediscovery score whose failure was transient or stuck."""
    row = (
        await auth.db.execute(
            text(
                "SELECT id, status, error_code, model, embedding_model"
                " FROM rediscovery_scores"
                " WHERE job_id = :job_id AND candidate_id = :candidate_id"
                " FOR UPDATE"
            ),
            {"job_id": job_id, "candidate_id": candidate_id},
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rediscovery score not found")
    if row.status != "FAILED" or row.error_code not in _REDISCOVERY_SCORE_RETRYABLE_ERRORS:
        raise HTTPException(status.HTTP_409_CONFLICT, "The rediscovery score cannot be retried")
    _validate_scoring_models(row.model, row.embedding_model)
    await usage.check_budget(auth.db, {"SCORING": 1, "EMBEDDING": 1})
    await auth.db.execute(
        text(
            "UPDATE rediscovery_scores SET status = 'PENDING', error_code = NULL,"
            "  attempts = 1, enqueued_at = now(), created_by = :user_id, updated_at = now()"
            " WHERE id = :id"
        ),
        {"id": row.id, "user_id": auth.user_id},
    )
    await audit.arecord(
        auth.db,
        actor_type="USER",
        actor_user_id=auth.user_id,
        action="job.rediscovery_score_retried",
        entity_id=job_id,
        before={"status": row.status, "error_code": row.error_code},
        after={"candidate_id": str(candidate_id), "status": "PENDING", "error_code": None},
        ip=auth.ip,
    )
    outbox.enqueue_after_commit(
        auth.db,
        score_candidate,
        (str(auth.tenant_id), str(job_id), str(candidate_id)),
    )
    refreshed = (await auth.db.execute(_SELECT_REDISCOVERY_SCORE_BY_ID, {"id": row.id})).one()
    return RediscoveryScore(**refreshed._mapping)


@router.post("/{job_id}/rediscovery/applications", status_code=status.HTTP_201_CREATED)
async def add_rediscovery_applications(
    job_id: uuid.UUID, body: AddCandidatesRequest, auth: LockedJob
) -> AddCandidatesResponse:
    """Add 1..50 eligible Talent Pool Candidates to the Job at Stage SCREENING (FR-A1.6)."""
    existing_ids = list(
        await auth.db.scalars(
            text(
                "SELECT candidate_id FROM applications"
                " WHERE job_id = :job_id AND candidate_id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"job_id": job_id, "ids": body.candidate_ids},
        )
    )
    if existing_ids:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "One or more Candidates already have an Application for this Job",
        )

    eligible_rows = (
        await auth.db.execute(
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
                f"  AND {_TALENT_POOL_ELIGIBLE}"
                " FOR UPDATE OF c"
            ),
            {"ids": body.candidate_ids},
        )
    ).all()
    cv_by_candidate = {
        row.candidate_id: row.cv_document_id
        for row in eligible_rows
        if row.cv_document_id is not None
    }
    if len(cv_by_candidate) != len(body.candidate_ids):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "One or more Candidates are not found or not eligible in the Talent Pool",
        )

    created: list[RediscoveryApplicationCreated] = []
    try:
        for candidate_id in body.candidate_ids:
            cv_id = cv_by_candidate[candidate_id]
            app_id: uuid.UUID = (
                await auth.db.execute(
                    text(
                        "INSERT INTO applications (tenant_id, job_id, candidate_id,"
                        "  cv_document_id, source, stage)"
                        " VALUES (:tenant_id, :job_id, :candidate_id, :cv_id,"
                        "  'REDISCOVERY', 'SCREENING')"
                        " RETURNING id"
                    ),
                    {
                        "tenant_id": auth.tenant_id,
                        "job_id": job_id,
                        "candidate_id": candidate_id,
                        "cv_id": cv_id,
                    },
                )
            ).scalar_one()
            await auth.db.execute(
                text(
                    "INSERT INTO application_stage_history (tenant_id, application_id,"
                    "  from_stage, to_stage, changed_by)"
                    " VALUES (:tenant_id, :app_id, NULL, 'SCREENING', :user_id)"
                ),
                {"tenant_id": auth.tenant_id, "app_id": app_id, "user_id": auth.user_id},
            )
            await audit.arecord(
                auth.db,
                actor_type="USER",
                actor_user_id=auth.user_id,
                action="application.created",
                entity_id=app_id,
                after={
                    "source": "REDISCOVERY",
                    "candidate_id": str(candidate_id),
                    "cv_document_id": str(cv_id),
                    "stage": "SCREENING",
                },
                ip=auth.ip,
            )
            created.append(
                RediscoveryApplicationCreated(
                    application_id=app_id,
                    candidate_id=candidate_id,
                    cv_document_id=cv_id,
                    source="REDISCOVERY",
                    stage="SCREENING",
                )
            )
    except IntegrityError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "One or more Candidates already have an Application for this Job",
        ) from exc

    await auth.db.execute(
        text("UPDATE candidates SET last_activity_at = now() WHERE id = ANY(CAST(:ids AS uuid[]))"),
        {"ids": body.candidate_ids},
    )
    await _carry_over_rediscovery_scores(auth.db, auth.tenant_id, job_id, auth.user_id, created)
    return AddCandidatesResponse(created=created)


def _snapshot_key(row: Any) -> tuple[str, str, str, str, str, str]:
    return (
        row.model,
        row.embedding_model,
        row.prompt_version,
        row.rubric_version,
        json.dumps(row.weights, sort_keys=True),
        json.dumps(row.criteria_snapshot, sort_keys=True),
    )


async def _carry_over_rediscovery_scores(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    user_id: uuid.UUID,
    created: Sequence[RediscoveryApplicationCreated],
) -> None:
    """Attach SCORED Rediscovery assessments onto the Job's Scoring Run / Score Results (US 21)."""
    await db.run_sync(
        lambda sync_session: carry_over_rediscovery_scores_sync(
            sync_session, tenant_id, job_id, user_id, created
        )
    )


def carry_over_rediscovery_scores_sync(
    session: Session,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    user_id: uuid.UUID,
    created: Sequence[RediscoveryApplicationCreated],
    *,
    campaign_id: uuid.UUID | None = None,
) -> None:
    """Sync mirror of `_carry_over_rediscovery_scores` for Campaign APPROVE (FR-A0, US 21)."""
    if not created:
        return
    app_by_cand = {item.candidate_id: item.application_id for item in created}
    scored_rows = session.execute(
        text(
            "SELECT candidate_id, cv_document_id, weights, criteria_snapshot, model,"
            "  embedding_model, prompt_version, rubric_version, technical_score,"
            "  soft_skills_score, experience_score, must_have_coverage, must_have_detail,"
            "  experience_detail, total_score, rubric_grades, fit_gap_report,"
            "  grounding_rate, enqueued_at"
            " FROM rediscovery_scores"
            " WHERE job_id = :job_id AND candidate_id = ANY(CAST(:ids AS uuid[]))"
            "  AND status = 'SCORED'"
        ),
        {"job_id": job_id, "ids": list(app_by_cand)},
    ).all()
    if not scored_rows:
        return
    running = session.scalar(
        text(
            "SELECT EXISTS (SELECT 1 FROM scoring_runs WHERE job_id = :id AND status = 'RUNNING')"
        ),
        {"id": job_id},
    )
    if running:
        return

    latest_run = session.execute(
        text(
            "SELECT id, weights, criteria_snapshot, model, embedding_model,"
            "  prompt_version, rubric_version"
            " FROM scoring_runs WHERE job_id = :job_id"
            " ORDER BY created_at DESC, id DESC LIMIT 1"
        ),
        {"job_id": job_id},
    ).one_or_none()

    run_id_by_key: dict[tuple[str, str, str, str, str, str], uuid.UUID] = {}
    if latest_run is not None and latest_run.embedding_model is not None:
        run_id_by_key[_snapshot_key(latest_run)] = latest_run.id

    for rs in scored_rows:
        key = _snapshot_key(rs)
        run_id = run_id_by_key.get(key)
        if run_id is None:
            run_id = session.execute(
                text(
                    "INSERT INTO scoring_runs (tenant_id, job_id, campaign_id, trigger_mode,"
                    "  weights, criteria_snapshot, model, embedding_model, prompt_version,"
                    "  rubric_version, status, created_by, completed_at)"
                    " VALUES (:tenant_id, :job_id, :campaign_id, 'MANUAL',"
                    "  CAST(:weights AS jsonb), CAST(:criteria AS jsonb), :model,"
                    "  :embedding_model, :prompt_version, :rubric_version, 'COMPLETED',"
                    "  :user_id, now())"
                    " RETURNING id"
                ),
                {
                    "tenant_id": tenant_id,
                    "job_id": job_id,
                    "campaign_id": campaign_id,
                    "weights": json.dumps(rs.weights),
                    "criteria": json.dumps(rs.criteria_snapshot),
                    "model": rs.model,
                    "embedding_model": rs.embedding_model,
                    "prompt_version": rs.prompt_version,
                    "rubric_version": rs.rubric_version,
                    "user_id": user_id,
                },
            ).scalar_one()
            run_id_by_key[key] = run_id

        session.execute(
            text(
                "INSERT INTO score_results (tenant_id, scoring_run_id, application_id,"
                "  cv_document_id, status, technical_score, soft_skills_score,"
                "  experience_score, must_have_coverage, must_have_detail, experience_detail,"
                "  total_score, rubric_grades, fit_gap_report, grounding_rate,"
                "  attempts, enqueued_at)"
                " VALUES (:tenant_id, :run_id, :app_id, :cv_id, 'SCORED',"
                "  :technical, :soft_skills, :experience, :coverage,"
                "  CAST(:detail AS jsonb), CAST(:timeline AS jsonb), :total,"
                "  CAST(:rubric AS jsonb), CAST(:report AS jsonb), :grounding,"
                "  1, :enqueued_at)"
                " ON CONFLICT (scoring_run_id, application_id) DO NOTHING"
            ),
            {
                "tenant_id": tenant_id,
                "run_id": run_id,
                "app_id": app_by_cand[rs.candidate_id],
                "cv_id": rs.cv_document_id,
                "technical": rs.technical_score,
                "soft_skills": rs.soft_skills_score,
                "experience": rs.experience_score,
                "coverage": rs.must_have_coverage,
                "detail": json.dumps(rs.must_have_detail),
                "timeline": json.dumps(rs.experience_detail),
                "total": rs.total_score,
                "rubric": json.dumps(rs.rubric_grades),
                "report": json.dumps(rs.fit_gap_report),
                "grounding": rs.grounding_rate,
                "enqueued_at": rs.enqueued_at,
            },
        )


@tenant_task(
    name="rediscovery.score_candidate",
    queue="llm",
    max_retries=len(ai.RETRY_BACKOFF_SECONDS),
)
def score_candidate(tenant_id: uuid.UUID, session: Session, job_id: str, candidate_id: str) -> None:
    """Deep-score one Talent Pool Candidate against a Job's frozen snapshot (FR-A1.6, FR-A1.3)."""
    row = session.execute(
        text(
            "SELECT rs.id, rs.job_id, rs.candidate_id, rs.criteria_snapshot, rs.weights,"
            "  rs.model, rs.embedding_model, rs.created_at, rs.created_by,"
            "  d.parsed_profile, d.storage_key AS cv_key, j.jd_document_key AS jd_key"
            " FROM rediscovery_scores rs"
            " JOIN cv_documents d ON d.id = rs.cv_document_id"
            " JOIN jobs j ON j.id = rs.job_id"
            " WHERE rs.job_id = :job_id AND rs.candidate_id = :candidate_id"
            "  AND rs.status = 'PENDING'"
            " FOR UPDATE OF rs"
        ),
        {"job_id": job_id, "candidate_id": candidate_id},
    ).one_or_none()
    if row is None:
        return  # redelivered (acks_late) after it finished

    result, error = scoring_runs.execute_scoring_call(
        session,
        tenant_id,
        row,
        as_of=row.created_at.date(),
        ref_type="rediscovery_score",
        llm_factory=llm_from_env,
        embedder_factory=embedder_from_env,
    )

    if error is None and result is not None:
        session.execute(
            text(
                "UPDATE rediscovery_scores SET status = 'SCORED', technical_score = :technical,"
                "  soft_skills_score = :soft_skills, experience_score = :experience,"
                "  total_score = :total, must_have_coverage = :coverage,"
                "  must_have_detail = CAST(:detail AS jsonb),"
                "  experience_detail = CAST(:timeline AS jsonb),"
                "  rubric_grades = CAST(:rubric AS jsonb),"
                "  fit_gap_report = CAST(:report AS jsonb), grounding_rate = :grounding,"
                "  error_code = NULL, updated_at = now()"
                " WHERE id = :id"
            ),
            scoring_runs.scored_update_params(row.id, result),
        )
        audit.record(
            session,
            actor_type="SYSTEM",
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
            session,
            row.created_by,
            "rediscovery.result",
            {
                "job_id": str(row.job_id),
                "candidate_id": str(row.candidate_id),
                "status": "SCORED",
            },
        )
    else:
        fail_score(
            session, row.id, row.created_by, row.job_id, row.candidate_id, error or "SCORING_FAILED"
        )


def fail_score(
    session: Session,
    score_id: uuid.UUID,
    user_id: uuid.UUID,
    job_id: uuid.UUID,
    candidate_id: uuid.UUID,
    error: str,
) -> None:
    """End a Rediscovery score as FAILED with error and notify the requester over SSE."""
    session.execute(
        text(
            "UPDATE rediscovery_scores SET status = 'FAILED', error_code = :code,"
            "  updated_at = now() WHERE id = :id"
        ),
        {"id": score_id, "code": error},
    )
    audit.record(
        session,
        actor_type="SYSTEM",
        action="rediscovery_score.scored",
        entity_id=score_id,
        before={"status": "PENDING"},
        after={
            "job_id": str(job_id),
            "candidate_id": str(candidate_id),
            "status": "FAILED",
            "error_code": error,
        },
    )
    events.publish(
        session,
        user_id,
        "rediscovery.result",
        {
            "job_id": str(job_id),
            "candidate_id": str(candidate_id),
            "status": "FAILED",
        },
    )
