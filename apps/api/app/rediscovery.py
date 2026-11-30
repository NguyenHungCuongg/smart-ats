"""Talent Rediscovery: Job/CV embeddings, Talent Pool vector search, and adding to Job (FR-A1.6).

Domain service functions (`arediscover_candidates` for FastAPI, `rediscover_candidates` for Celery
workers and the Smart Recruitment Agent's `rediscover_candidates` tool) run one pgvector HNSW query
under PostgreSQL Forced RLS (SAD §5.5, ADR-0005, NFR-PERF-07). Rediscovery never creates
Applications or sends Candidate communication on its own; only the Recruiter's explicit selection
endpoint creates Applications (`source = 'REDISCOVERY'`, `stage = 'SCREENING'`).
"""

from __future__ import annotations

import asyncio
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

from app import ai, audit, usage
from app.jobs import JobManager, LockedJob
from smart_ats_scoring.embedding import (
    DIMENSIONS,
    TextEmbedding,
    cv_embedding_text,
    embed_text,
    embedder_from_env,
    job_embedding_text,
)
from smart_ats_scoring.llm import is_transient_error

log = logging.getLogger(__name__)

# FR-A1.6: Top 50 Candidates from Talent Pool per Job.
MAX_REDISCOVERY_CANDIDATES = 50

router = APIRouter(prefix="/api/jobs")


class RediscoveryCandidate(BaseModel):
    candidate_id: uuid.UUID
    full_name: str | None
    email: str | None
    cv_document_id: uuid.UUID
    file_name: str
    last_activity_at: datetime
    similarity: float


class RediscoveryResponse(BaseModel):
    embedding_model: str
    candidates: list[RediscoveryCandidate]


class AddCandidatesRequest(BaseModel):
    candidate_ids: list[uuid.UUID]

    @field_validator("candidate_ids")
    @classmethod
    def _validate_candidate_ids(cls, value: list[uuid.UUID]) -> list[uuid.UUID]:
        if not (1 <= len(value) <= MAX_REDISCOVERY_CANDIDATES):
            raise ValueError(f"Choose between 1 and {MAX_REDISCOVERY_CANDIDATES} Candidates")
        if len(set(value)) != len(value):
            raise ValueError("Duplicate candidate_ids are not allowed")
        return value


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


_SELECT_JOB_FOR_EMBEDDING = text(
    "SELECT id, title, level, criteria, criteria_confirmed_at,"
    "  criteria_embedding::text AS criteria_embedding_text, criteria_embedding_model"
    " FROM jobs WHERE id = :job_id"
)

_UPDATE_JOB_EMBEDDING = text(
    "UPDATE jobs SET criteria_embedding = CAST(:embedding AS vector),"
    "  criteria_embedding_model = :model WHERE id = :job_id"
)

# SAD §5.5, ADR-0005, NFR-PERF-07: single HNSW-indexed SQL query under Forced RLS.
# Ordering directly by `d.embedding <=> CAST(:job_embedding AS vector)` lets PostgreSQL use
# `cv_documents_embedding_hnsw_idx`, and `hnsw.iterative_scan = strict_order` ensures pgvector
# scans past filtered/older CVs until `LIMIT :limit` eligible Candidates are returned.
_REDISCOVERY_QUERY = text(
    "SELECT"
    "  c.id AS candidate_id,"
    "  c.full_name,"
    "  c.email,"
    "  d.id AS cv_document_id,"
    "  d.file_name,"
    "  c.last_activity_at,"
    "  (1 - (d.embedding <=> CAST(:job_embedding AS vector))) AS similarity"
    " FROM cv_documents d"
    " JOIN candidates c ON c.id = d.candidate_id"
    " WHERE d.parse_status = 'PARSED'"
    "  AND d.embedding IS NOT NULL"
    "  AND d.embedding_model = :embedding_model"
    "  AND NOT EXISTS ("
    "    SELECT 1 FROM cv_documents d2"
    "    WHERE d2.candidate_id = d.candidate_id"
    "      AND d2.parse_status = 'PARSED'"
    "      AND d2.embedding IS NOT NULL"
    "      AND d2.embedding_model = :embedding_model"
    "      AND (d2.created_at, d2.id) > (d.created_at, d.id)"
    "  )"
    "  AND c.anonymized_at IS NULL"
    "  AND c.last_activity_at >= now() - make_interval("
    "    months => (SELECT retention_months FROM tenants)"
    "  )"
    "  AND c.consent_source IN ('PUBLIC_APPLY_CONSENT', 'RECRUITER_ATTESTED')"
    "  AND c.consent_at IS NOT NULL"
    "  AND NOT EXISTS ("
    "    SELECT 1 FROM applications a"
    "    WHERE a.job_id = :job_id AND a.candidate_id = c.id"
    "  )"
    " ORDER BY d.embedding <=> CAST(:job_embedding AS vector) ASC"
    " LIMIT :limit"
)


def _require_embedding_model() -> str:
    model = configured_embedding_model()
    if model is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The embedding model is not configured or has no price in the ledger",
        )
    return model


def _job_criteria_text(job: Any) -> str:
    criteria = {**(job.criteria or {}), "title": job.title, "level": job.level}
    embed_input = job_embedding_text(criteria)
    if not embed_input:
        raise HTTPException(status.HTTP_409_CONFLICT, "Job criteria are empty")
    return embed_input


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
        )
        for row in rows
    ]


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
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    if job.criteria_confirmed_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Confirm the Job's criteria first")

    embedding_model = _require_embedding_model()
    if job.criteria_embedding_text is not None and job.criteria_embedding_model == embedding_model:
        vector_literal = str(job.criteria_embedding_text)
    else:
        embed_input = _job_criteria_text(job)
        await usage.check_budget(db, {"EMBEDDING": 1})
        try:
            embedder = embedder_from_env(embedding_model, max_retries=0)
        except LookupError as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "The embedding model has no similarity threshold",
            ) from exc
        if await ai.is_degraded_async():
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "The AI service is temporarily unavailable",
            )
        try:
            embedded = await asyncio.to_thread(embed_text, embed_input, embedder)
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
    return RediscoveryResponse(
        embedding_model=embedding_model,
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
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    if job.criteria_confirmed_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Confirm the Job's criteria first")

    embedding_model = _require_embedding_model()
    if job.criteria_embedding_text is not None and job.criteria_embedding_model == embedding_model:
        vector_literal = str(job.criteria_embedding_text)
    else:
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
    return RediscoveryResponse(
        embedding_model=embedding_model,
        candidates=_map_candidates(rows),
    )


@router.get("/{job_id}/rediscovery")
async def get_rediscovery(job_id: uuid.UUID, auth: JobManager) -> RediscoveryResponse:
    """Top 50 matching Talent Pool Candidates for a confirmed Job (FR-A1.6).

    Never creates Applications or sends Candidate emails.
    """
    return await arediscover_candidates(auth.db, job_id, auth.user_id)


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
                "  AND c.anonymized_at IS NULL"
                "  AND c.last_activity_at >= now() - make_interval("
                "    months => (SELECT retention_months FROM tenants)"
                "  )"
                "  AND c.consent_source IN ('PUBLIC_APPLY_CONSENT', 'RECRUITER_ATTESTED')"
                "  AND c.consent_at IS NOT NULL"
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
    return AddCandidatesResponse(created=created)
