"""Talent Rediscovery: Job/CV embeddings, HNSW search, Talent Pool uploads, and adding to Job
(FR-A1.6, FR-A1.2, FR-C1.3, FR-C1.4, FR-C1.5, NFR-PERF-07).
"""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app import ai, apply, audit, emails, events, rediscovery, storage, uploads
from app.auth import _redis
from app.db import tenant_session
from app.main import app
from smart_ats_scoring import embedding, pricing
from smart_ats_scoring.embedding import DIMENSIONS, EmbeddingResult
from smart_ats_scoring.llm import LlmResult, Usage
from smart_ats_scoring.scoring import PROMPT_VERSION, RUBRIC_VERSION
from tests.test_jobs import CONFIRMATION, FakeLlm, UnusableLlm, User, make_user
from tests.test_scoring_runs import (
    CV as SCORING_CV,
)
from tests.test_scoring_runs import (
    EMBEDDING_MODEL,
    MODEL,
    SCORED,
    calibrate_embedding,
    make_job,
    query,
)
from tests.test_tenancy import owner_engine
from tests.test_uploads import CV, PROFILE
from tests.test_usage import set_tenant_limits

pytestmark = [pytest.mark.usefixtures("database"), pytest.mark.usefixtures("redis")]


def _unit_vector(angle_rad: float) -> list[float]:
    """A 1536-dim unit vector in the (0, 1) plane with exact cosine = cos(a - b)."""
    vec = [0.0] * DIMENSIONS
    vec[0] = math.cos(angle_rad)
    vec[1] = math.sin(angle_rad)
    return vec


class RecordingEmbedder:
    """Fake Embedder returning deterministic 1536-dim vectors and recording every input text."""

    def __init__(self, vector: list[float] | None = None, model: str = EMBEDDING_MODEL) -> None:
        self.model = model
        self.vector = vector or _unit_vector(0.0)
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]) -> EmbeddingResult:
        self.calls.append(list(texts))
        return EmbeddingResult([list(self.vector) for _ in texts], Usage(self.model, 25, 0, 0))


@pytest.fixture(autouse=True)
def jwt_and_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET", "test-secret-at-least-32-bytes-long!")
    monkeypatch.setenv("LLM_EXTRACTION_MODEL", "test-model")
    monkeypatch.setenv("LLM_REASONING_MODEL", MODEL)
    monkeypatch.setitem(
        pricing.PRICES, "test-model", pricing.Price(Decimal("1"), Decimal("0.5"), Decimal("2"))
    )
    monkeypatch.setitem(
        pricing.PRICES, MODEL, pricing.Price(Decimal("2"), Decimal("0.2"), Decimal("10"))
    )
    calibrate_embedding(monkeypatch)


@pytest.fixture(autouse=True)
def objects(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(storage, "put", lambda key, data: stored.__setitem__(key, data))
    monkeypatch.setattr(storage, "get", lambda key: stored[key])
    return stored


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.fixture
def recruiter() -> User:
    return make_user()


def _insert_candidate_cv(
    user: User,
    *,
    full_name: str,
    email: str | None = None,
    vector: list[float] | None = None,
    embedding_model: str | None = EMBEDDING_MODEL,
    parse_status: str = "PARSED",
    file_name: str = "cv.docx",
    last_activity_sql: str = "now()",
    anonymized: bool = False,
    created_at_sql: str = "now()",
    candidate_id: uuid.UUID | None = None,
    objects: dict[str, bytes] | None = None,
    cv_bytes: bytes = SCORING_CV,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a Candidate (or reuse candidate_id) and one CV Document directly as ats_app."""
    storage_key = f"t/{user.tenant_id}/cv/{uuid.uuid4()}.docx"
    if objects is not None:
        objects[storage_key] = cv_bytes
    with tenant_session(user.tenant_id) as session:
        if candidate_id is None:
            candidate_id = session.execute(
                text(
                    "INSERT INTO candidates (tenant_id, full_name, email, consent_source,"
                    f"  consent_at, last_activity_at, anonymized_at)"
                    " VALUES (:tid, :name, :email, 'RECRUITER_ATTESTED', now(),"
                    f"  {last_activity_sql}, CASE WHEN :anon THEN now() ELSE NULL END)"
                    " RETURNING id"
                ),
                {
                    "tid": user.tenant_id,
                    "name": full_name,
                    "email": email,
                    "anon": anonymized,
                },
            ).scalar_one()
        vec_lit = rediscovery.format_vector(vector) if vector is not None else None
        cv_id: uuid.UUID = session.execute(
            text(
                "INSERT INTO cv_documents (tenant_id, candidate_id, storage_key, file_name,"
                "  mime_type, sha256, parse_status, parsed_profile, blind_profile,"
                "  embedding, embedding_model, created_at)"
                " VALUES (:tid, :cid, :key, :fname, 'application/pdf', :sha, :status,"
                "  CAST(:prof AS jsonb), CAST(:prof AS jsonb),"
                f"  CAST(:emb AS vector), :emodel, {created_at_sql})"
                " RETURNING id"
            ),
            {
                "tid": user.tenant_id,
                "cid": candidate_id,
                "key": storage_key,
                "fname": file_name,
                "sha": uuid.uuid4().hex,
                "status": parse_status,
                "prof": json.dumps(PROFILE),
                "emb": vec_lit,
                "emodel": embedding_model if vec_lit is not None else None,
            },
        ).scalar_one()
    assert candidate_id is not None
    return candidate_id, cv_id


async def test_talent_pool_upload_embeds_cv_without_creating_application(
    client: AsyncClient,
    recruiter: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enqueued: list[tuple[str, ...]] = []
    monkeypatch.setattr(uploads.parse_cv, "delay", lambda *args: enqueued.append(args))
    monkeypatch.setattr(uploads, "llm_from_env", lambda m, **_: FakeLlm(PROFILE))
    embedder = RecordingEmbedder(_unit_vector(0.1))
    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: embedder)

    # Consent required (FR-A1.2).
    refused = await client.post(
        "/api/talent-pool/uploads",
        headers=recruiter.headers,
        files=[("files", ("an.docx", CV))],
        data={"consent_confirmed": "false"},
    )
    assert refused.status_code == 422

    # Unsupported file rejected by magic bytes.
    bad_type = await client.post(
        "/api/talent-pool/uploads",
        headers=recruiter.headers,
        files=[("files", ("bad.pdf", b"plain text not pdf"))],
        data={"consent_confirmed": "true"},
    )
    assert bad_type.status_code == 415

    # AI Budget exceeded -> 402 before storing or enqueueing.
    set_tenant_limits(recruiter.tenant_id, budget_usd=Decimal("0.00"))
    budget_refused = await client.post(
        "/api/talent-pool/uploads",
        headers=recruiter.headers,
        files=[("files", ("an.docx", CV))],
        data={"consent_confirmed": "true"},
    )
    assert budget_refused.status_code == 402
    assert enqueued == []
    set_tenant_limits(recruiter.tenant_id, budget_usd=Decimal("10.00"))

    # Valid Talent Pool upload succeeds (202) with job_id = NULL.
    resp = await client.post(
        "/api/talent-pool/uploads",
        headers=recruiter.headers,
        files=[("files", ("an.docx", CV))],
        data={"consent_confirmed": "true"},
    )
    assert resp.status_code == 202
    assert len(enqueued) == 1

    uploads.parse_cv.apply(args=enqueued.pop(0)).get()

    batches = (await client.get("/api/talent-pool/uploads", headers=recruiter.headers)).json()
    assert len(batches) == 1
    assert batches[0]["status"] == "COMPLETED"
    assert batches[0]["items"][0]["status"] == "SUCCEEDED"

    # Candidate & CV Document exist with 1536-dim embedding; ZERO Applications created.
    assert query(recruiter, "SELECT job_id FROM upload_batches") == [{"job_id": None}]
    assert query(recruiter, "SELECT id FROM applications") == []
    [cv_row] = query(
        recruiter,
        "SELECT id, embedding_model, vector_dims(embedding) AS dims FROM cv_documents",
    )
    assert cv_row["embedding_model"] == EMBEDDING_MODEL
    assert cv_row["dims"] == DIMENSIONS
    # Blind Profile only: candidate PII never sent to the Embedder (FR-C2.4).
    assert len(embedder.calls) == 1
    embedded_text = embedder.calls[0][0]
    assert "Nguyễn Văn An" not in embedded_text
    assert "an.nguyen@example.com" not in embedded_text
    assert "0901234567" not in embedded_text
    assert "https://github.com/annguyen" not in embedded_text

    # AI Usage Ledger records both CV_PARSE and EMBEDDING against cv_document.
    usage_rows = query(
        recruiter,
        "SELECT feature, ref_type, ref_id FROM ai_usage_entries ORDER BY feature",
    )
    assert usage_rows == [
        {"feature": "CV_PARSE", "ref_type": "cv_document", "ref_id": cv_row["id"]},
        {"feature": "EMBEDDING", "ref_type": "cv_document", "ref_id": cv_row["id"]},
    ]


async def test_public_apply_parse_cv_stores_embedding_and_usage(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _redis().flushdb()
    enqueued_apply: list[tuple[str, ...]] = []
    monkeypatch.setattr(apply.parse_cv, "delay", lambda *args: enqueued_apply.append(args))
    monkeypatch.setattr(emails.send_email, "delay", lambda *args: None)
    monkeypatch.setattr(apply, "llm_from_env", lambda m: FakeLlm(PROFILE))
    embedder = RecordingEmbedder(_unit_vector(0.2))
    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: embedder)

    job_id = make_job(recruiter, objects)
    slug = f"apply-{uuid.uuid4().hex[:8]}"
    query(
        recruiter,
        "UPDATE jobs SET status = 'PUBLISHED', public_apply_enabled = true,"
        "  public_slug = :slug WHERE id = :id RETURNING id",
        slug=slug,
        id=job_id,
    )

    resp = await client.post(
        f"/api/apply/{slug}",
        data={"full_name": "Nguyễn Văn An", "email": "an.apply@example.com", "consent": "true"},
        files={"file": ("an.docx", CV)},
    )
    assert resp.status_code == 200
    assert len(enqueued_apply) == 1

    apply.parse_cv.apply(args=enqueued_apply.pop(0)).get()

    [cv_row] = query(
        recruiter,
        "SELECT id, embedding_model, vector_dims(embedding) AS dims FROM cv_documents",
    )
    assert cv_row["embedding_model"] == EMBEDDING_MODEL
    assert cv_row["dims"] == DIMENSIONS
    [emb_usage] = query(
        recruiter,
        "SELECT feature, ref_type, ref_id FROM ai_usage_entries WHERE feature = 'EMBEDDING'",
    )
    assert emb_usage == {"feature": "EMBEDDING", "ref_type": "cv_document", "ref_id": cv_row["id"]}


async def test_job_embedding_is_cached_and_reset_when_criteria_reconfirmed(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unconfirmed_job = make_job(recruiter, objects, confirmed=False)
    assert (
        await client.get(f"/api/jobs/{unconfirmed_job}/rediscovery", headers=recruiter.headers)
    ).status_code == 409

    job_id = make_job(recruiter, objects, confirmed=True)
    embedder = RecordingEmbedder(_unit_vector(0.0))
    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: embedder)

    # Unpriced embedding model -> 503.
    monkeypatch.setenv("EMBEDDING_MODEL", "unpriced-embedding")
    assert (
        await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    ).status_code == 503
    monkeypatch.setenv("EMBEDDING_MODEL", EMBEDDING_MODEL)

    # AI Budget exceeded -> 402 before calling Embedder.
    set_tenant_limits(recruiter.tenant_id, budget_usd=Decimal("0.00"))
    budget_resp = await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    assert budget_resp.status_code == 402
    assert embedder.calls == []
    set_tenant_limits(recruiter.tenant_id, budget_usd=Decimal("10.00"))

    # First call generates and stores criteria_embedding + usage entry.
    first = await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    assert first.status_code == 200
    assert len(embedder.calls) == 1
    [job_row] = query(
        recruiter,
        "SELECT criteria_embedding_model, vector_dims(criteria_embedding) AS dims"
        " FROM jobs WHERE id = :id",
        id=job_id,
    )
    assert job_row == {"criteria_embedding_model": EMBEDDING_MODEL, "dims": DIMENSIONS}
    usage_entries = query(
        recruiter,
        "SELECT feature, ref_type, ref_id FROM ai_usage_entries WHERE feature = 'EMBEDDING'",
    )
    assert usage_entries == [
        {"feature": "EMBEDDING", "ref_type": "job", "ref_id": uuid.UUID(job_id)}
    ]

    # Second call reuses stored criteria_embedding without calling Embedder or billing again.
    second = await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    assert second.status_code == 200
    assert len(embedder.calls) == 1

    # Reconfirming criteria resets criteria_embedding = NULL, triggering refresh on next query.
    reconfirm = await client.put(
        f"/api/jobs/{job_id}/criteria", headers=recruiter.headers, json=CONFIRMATION
    )
    assert reconfirm.status_code == 200
    [cleared] = query(
        recruiter,
        "SELECT criteria_embedding IS NULL AS emb_null, criteria_embedding_model"
        " FROM jobs WHERE id = :id",
        id=job_id,
    )
    assert cleared == {"emb_null": True, "criteria_embedding_model": None}

    third = await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    assert third.status_code == 200
    assert len(embedder.calls) == 2

    # Archived Job without cached embedding is read-only (409) and never calls Embedder.
    archived_job = make_job(recruiter, objects, confirmed=True)
    query(
        recruiter,
        "UPDATE jobs SET status = 'ARCHIVED' WHERE id = :id RETURNING id",
        id=archived_job,
    )
    archived_resp = await client.get(
        f"/api/jobs/{archived_job}/rediscovery", headers=recruiter.headers
    )
    assert archived_resp.status_code == 409
    assert len(embedder.calls) == 2


async def test_rediscovery_filters_ranks_top_50_and_supports_sync_domain_service(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = make_job(recruiter, objects, confirmed=True)
    other_job_id = make_job(recruiter, objects, confirmed=True)
    embedder = RecordingEmbedder(_unit_vector(0.0))
    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: embedder)

    # 1. Eligible closest match (angle 0.0 -> similarity 1.0) with 2 PARSED CVs:
    #    older CV has lower similarity (angle 1.2), newer has 1.0 -> must return newer.
    c_multi, _old_cv = _insert_candidate_cv(
        recruiter,
        full_name="Trần Minh Anh",
        email="minhanh@example.com",
        vector=_unit_vector(1.2),
        file_name="old.pdf",
        created_at_sql="now() - interval '2 days'",
    )
    _, newer_cv = _insert_candidate_cv(
        recruiter,
        full_name="Trần Minh Anh",
        candidate_id=c_multi,
        vector=_unit_vector(0.0),
        file_name="latest.pdf",
        created_at_sql="now() - interval '1 day'",
    )
    # Also add a FAILED newer CV for same candidate -> must be ignored.
    _insert_candidate_cv(
        recruiter,
        full_name="Trần Minh Anh",
        candidate_id=c_multi,
        vector=None,
        parse_status="FAILED",
        file_name="broken.pdf",
        created_at_sql="now()",
    )

    # 2. Eligible candidate previously REJECTED on a DIFFERENT job -> MUST remain eligible.
    c_rejected_other, cv_rejected_other = _insert_candidate_cv(
        recruiter,
        full_name="Lê Hoàng Nam",
        email="nam@example.com",
        vector=_unit_vector(0.2),
        file_name="nam.pdf",
    )
    query(
        recruiter,
        "INSERT INTO applications (tenant_id, job_id, candidate_id, cv_document_id, source, stage)"
        " VALUES (:tid, :jid, :cid, :cv, 'UPLOAD', 'REJECTED') RETURNING id",
        tid=recruiter.tenant_id,
        jid=other_job_id,
        cid=c_rejected_other,
        cv=cv_rejected_other,
    )

    # 3. Excluded: already applied (and REJECTED) on CURRENT job.
    c_rejected_same, cv_rejected_same = _insert_candidate_cv(
        recruiter,
        full_name="Phạm Đã Loại",
        email="rejected@example.com",
        vector=_unit_vector(0.01),
    )
    query(
        recruiter,
        "INSERT INTO applications (tenant_id, job_id, candidate_id, cv_document_id, source, stage)"
        " VALUES (:tid, :jid, :cid, :cv, 'UPLOAD', 'REJECTED') RETURNING id",
        tid=recruiter.tenant_id,
        jid=job_id,
        cid=c_rejected_same,
        cv=cv_rejected_same,
    )

    # 4. Excluded: anonymized candidate (FR-C1.5).
    c_anon, _ = _insert_candidate_cv(
        recruiter,
        full_name="Đã Ẩn Danh",
        vector=_unit_vector(0.02),
        anonymized=True,
    )

    # 5. Excluded: outside Tenant retention_months (default 12 months -> 15 months ago).
    c_expired, _ = _insert_candidate_cv(
        recruiter,
        full_name="Hết Hạn Retention",
        vector=_unit_vector(0.03),
        last_activity_sql="now() - interval '15 months'",
    )

    # 6. Excluded: different embedding_model, and Candidate whose newest PARSED CV lacks embedding.
    c_other_model, _ = _insert_candidate_cv(
        recruiter,
        full_name="Model Khác",
        vector=_unit_vector(0.04),
        embedding_model="some-other-model",
    )
    c_stale_embed, _ = _insert_candidate_cv(
        recruiter,
        full_name="CV Mới Chưa Nhúng",
        vector=_unit_vector(0.005),
        file_name="older-embedded.pdf",
        created_at_sql="now() - interval '2 days'",
    )
    _insert_candidate_cv(
        recruiter,
        full_name="CV Mới Chưa Nhúng",
        candidate_id=c_stale_embed,
        vector=None,
        parse_status="PARSED",
        file_name="newer-no-embedding.pdf",
        created_at_sql="now()",
    )

    # 7. Add 52 more eligible candidates with larger angles so total eligible > 50 (capped at 50).
    for i in range(52):
        _insert_candidate_cv(
            recruiter,
            full_name=f"Pool Candidate {i}",
            email=f"pool{i}@example.com",
            vector=_unit_vector(0.3 + i * 0.02),
            file_name=f"pool-{i}.pdf",
        )

    resp = await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["embedding_model"] == EMBEDDING_MODEL
    candidates = payload["candidates"]
    assert len(candidates) == 50

    returned_ids = [c["candidate_id"] for c in candidates]
    # No duplicates, exact exclusion of ineligible candidates.
    assert len(set(returned_ids)) == 50
    for excluded in (c_rejected_same, c_anon, c_expired, c_other_model, c_stale_embed):
        assert str(excluded) not in returned_ids

    # Top 2 must be c_multi (using latest.pdf, similarity 1.0) then c_rejected_other.
    assert candidates[0]["candidate_id"] == str(c_multi)
    assert candidates[0]["cv_document_id"] == str(newer_cv)
    assert candidates[0]["file_name"] == "latest.pdf"
    assert candidates[0]["similarity"] == pytest.approx(1.0, abs=1e-4)
    assert candidates[1]["candidate_id"] == str(c_rejected_other)
    assert candidates[1]["similarity"] == pytest.approx(math.cos(0.2), abs=1e-3)
    # Strictly non-increasing similarity.
    sims = [c["similarity"] for c in candidates]
    assert sims == sorted(sims, reverse=True)

    # FR-A1.6 AC 3: searching never creates Applications or email_messages.
    assert query(recruiter, "SELECT id FROM applications WHERE job_id = :jid", jid=job_id) == [
        # Only the pre-existing REJECTED application we seeded above.
        *query(
            recruiter,
            "SELECT id FROM applications WHERE job_id = :jid AND candidate_id = :cid",
            jid=job_id,
            cid=c_rejected_same,
        )
    ]
    assert query(recruiter, "SELECT id FROM email_messages") == []

    # Sync domain service (for Agent `rediscover_candidates` tool) returns identical ranking.
    with tenant_session(recruiter.tenant_id) as session:
        sync_res = rediscovery.rediscover_candidates(
            session, recruiter.tenant_id, uuid.UUID(job_id), recruiter.id
        )
    assert [str(c.candidate_id) for c in sync_res.candidates] == returned_ids


async def test_add_rediscovery_candidates_creates_screening_applications_history_and_audit(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = make_job(recruiter, objects, confirmed=True)
    embedder = RecordingEmbedder(_unit_vector(0.0))
    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: embedder)

    cand_id, _old_cv = _insert_candidate_cv(
        recruiter,
        full_name="Vũ Quốc Bảo",
        email="bao@example.com",
        vector=_unit_vector(0.1),
        file_name="bao-v1.pdf",
        last_activity_sql="now() - interval '30 days'",
        created_at_sql="now() - interval '2 days'",
    )
    _, latest_cv = _insert_candidate_cv(
        recruiter,
        full_name="Vũ Quốc Bảo",
        candidate_id=cand_id,
        vector=_unit_vector(0.05),
        file_name="bao-v2.pdf",
        created_at_sql="now()",
    )
    anon_id, _ = _insert_candidate_cv(
        recruiter, full_name="Ẩn Danh", vector=_unit_vector(0.0), anonymized=True
    )
    expired_id, _ = _insert_candidate_cv(
        recruiter,
        full_name="Hết Hạn",
        vector=_unit_vector(0.0),
        last_activity_sql="now() - interval '20 months'",
    )

    # Validation: empty or duplicate -> 422.
    assert (
        await client.post(
            f"/api/jobs/{job_id}/rediscovery/applications",
            headers=recruiter.headers,
            json={"candidate_ids": []},
        )
    ).status_code == 422
    assert (
        await client.post(
            f"/api/jobs/{job_id}/rediscovery/applications",
            headers=recruiter.headers,
            json={"candidate_ids": [str(cand_id), str(cand_id)]},
        )
    ).status_code == 422

    # Ineligible / missing candidates -> 404.
    for bad_id in (uuid.uuid4(), anon_id, expired_id):
        assert (
            await client.post(
                f"/api/jobs/{job_id}/rediscovery/applications",
                headers=recruiter.headers,
                json={"candidate_ids": [str(bad_id)]},
            )
        ).status_code == 404

    # Eligible candidate -> 201 Created at SCREENING with source = REDISCOVERY.
    before_activity = query(
        recruiter, "SELECT last_activity_at FROM candidates WHERE id = :id", id=cand_id
    )[0]["last_activity_at"]
    resp = await client.post(
        f"/api/jobs/{job_id}/rediscovery/applications",
        headers=recruiter.headers,
        json={"candidate_ids": [str(cand_id)]},
    )
    assert resp.status_code == 201
    [created] = resp.json()["created"]
    assert created["candidate_id"] == str(cand_id)
    assert created["cv_document_id"] == str(latest_cv)
    assert created["source"] == "REDISCOVERY"
    assert created["stage"] == "SCREENING"

    # Candidate's last_activity_at refreshed.
    after_activity = query(
        recruiter, "SELECT last_activity_at FROM candidates WHERE id = :id", id=cand_id
    )[0]["last_activity_at"]
    assert after_activity > before_activity

    # application_stage_history recorded with from_stage = NULL, to_stage = SCREENING.
    history = query(
        recruiter,
        "SELECT from_stage, to_stage, changed_by FROM application_stage_history"
        " WHERE application_id = :app_id",
        app_id=created["application_id"],
    )
    assert history == [{"from_stage": None, "to_stage": "SCREENING", "changed_by": recruiter.id}]

    # Audit Log recorded application.created.
    timeline = (
        await client.get(
            f"/api/applications/{created['application_id']}/timeline",
            headers=recruiter.headers,
        )
    ).json()
    assert len(timeline["items"]) == 1
    assert timeline["items"][0]["action"] == "application.created"
    assert timeline["items"][0]["after"] == {
        "source": "REDISCOVERY",
        "candidate_id": str(cand_id),
        "cv_document_id": str(latest_cv),
        "stage": "SCREENING",
    }

    # Candidate disappears from Rediscovery and appears in Job Applications at SCREENING.
    remaining = (
        await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    ).json()["candidates"]
    assert all(c["candidate_id"] != str(cand_id) for c in remaining)
    apps = (await client.get(f"/api/jobs/{job_id}/applications", headers=recruiter.headers)).json()
    assert [(a["candidate_id"], a["source"], a["stage"]) for a in apps] == [
        (str(cand_id), "REDISCOVERY", "SCREENING")
    ]

    # Adding the same Candidate a second time -> 409 Conflict.
    dup = await client.post(
        f"/api/jobs/{job_id}/rediscovery/applications",
        headers=recruiter.headers,
        json={"candidate_ids": [str(cand_id)]},
    )
    assert dup.status_code == 409

    # Adding on an ARCHIVED Job -> 409 Conflict.
    other_cand, _ = _insert_candidate_cv(
        recruiter, full_name="Ứng Viên Mới", vector=_unit_vector(0)
    )
    query(recruiter, "UPDATE jobs SET status = 'ARCHIVED' WHERE id = :id RETURNING id", id=job_id)
    archived = await client.post(
        f"/api/jobs/{job_id}/rediscovery/applications",
        headers=recruiter.headers,
        json={"candidate_ids": [str(other_cand)]},
    )
    assert archived.status_code == 409


@pytest.mark.cross_tenant
async def test_rediscovery_enforces_cross_tenant_rls_isolation(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = make_user()
    embedder = RecordingEmbedder(_unit_vector(0.0))
    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: embedder)

    job_a = make_job(recruiter, objects, confirmed=True)
    job_b = make_job(other, objects, confirmed=True)
    cand_a, _ = _insert_candidate_cv(
        recruiter, full_name="Tenant A Candidate", email="a@ta.example", vector=_unit_vector(0.0)
    )

    # Tenant B gets 0 candidates from Tenant A despite identical 1536-dim vectors.
    res_b = await client.get(f"/api/jobs/{job_b}/rediscovery", headers=other.headers)
    assert res_b.status_code == 200
    assert res_b.json()["candidates"] == []

    # Tenant B accessing Tenant A's Job Rediscovery endpoints gets 404 (SAD §4.3).
    assert (
        await client.get(f"/api/jobs/{job_a}/rediscovery", headers=other.headers)
    ).status_code == 404
    assert (
        await client.post(
            f"/api/jobs/{job_a}/rediscovery/applications",
            headers=other.headers,
            json={"candidate_ids": [str(cand_a)]},
        )
    ).status_code == 404

    # Tenant B trying to add Tenant A's Candidate into Tenant B's Job gets 404.
    assert (
        await client.post(
            f"/api/jobs/{job_b}/rediscovery/applications",
            headers=other.headers,
            json={"candidate_ids": [str(cand_a)]},
        )
    ).status_code == 404


@pytest.mark.cross_tenant
async def test_talent_pool_uploads_retry_and_cross_tenant_isolation(
    client: AsyncClient,
    recruiter: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enqueued: list[tuple[str, ...]] = []
    monkeypatch.setattr(uploads.parse_cv, "delay", lambda *args: enqueued.append(args))
    other = make_user()

    created = await client.post(
        "/api/talent-pool/uploads",
        headers=recruiter.headers,
        files=[("files", ("pool.docx", CV))],
        data={"consent_confirmed": "true"},
    )
    assert created.status_code == 202
    [item_id] = created.json()["item_ids"]
    enqueued.clear()

    # Cross-tenant: Tenant B sees zero Talent Pool batches and gets 404 on retry.
    assert (await client.get("/api/talent-pool/uploads", headers=other.headers)).json() == []
    assert (
        await client.post(f"/api/talent-pool/uploads/items/{item_id}/retry", headers=other.headers)
    ).status_code == 404

    # Non-retryable item (PENDING) -> 409.
    assert (
        await client.post(
            f"/api/talent-pool/uploads/items/{item_id}/retry", headers=recruiter.headers
        )
    ).status_code == 409

    # Mark failed with LLM_UNAVAILABLE -> retry re-enqueues (202).
    query(
        recruiter,
        "UPDATE upload_batch_items SET status = 'FAILED', error_code = 'LLM_UNAVAILABLE'"
        " WHERE id = :id RETURNING id",
        id=item_id,
    )
    retried = await client.post(
        f"/api/talent-pool/uploads/items/{item_id}/retry", headers=recruiter.headers
    )
    assert retried.status_code == 202
    assert retried.json()["status"] == "PENDING"
    assert enqueued == [(str(recruiter.tenant_id), item_id)]


def test_hnsw_rediscovery_benchmark_meets_nfr_perf_07_on_10000_cvs(
    objects: dict[str, bytes],
) -> None:
    """NFR-PERF-07: HNSW Rediscovery query P95 <= 500 ms across 10,000 1536-dim CV Documents."""
    bench_user = make_user()
    job_id = make_job(bench_user, objects, confirmed=True)
    query_vec = rediscovery.format_vector(_unit_vector(0.0))
    query(
        bench_user,
        "UPDATE jobs SET criteria_embedding = CAST(:emb AS vector),"
        "  criteria_embedding_model = :model WHERE id = :id RETURNING id",
        emb=query_vec,
        model=EMBEDDING_MODEL,
        id=job_id,
    )

    # Seed 10,000 Candidates & 10,000 PARSED CV Documents with 1536-dim vectors directly in SQL
    # (generate_series + array_fill keeps setup under a few seconds while populating 1536 dims).
    with tenant_session(bench_user.tenant_id) as session:
        session.execute(
            text(
                "WITH inserted_cands AS ("
                "  INSERT INTO candidates (tenant_id, full_name, email, consent_source,"
                "    consent_at, last_activity_at)"
                "  SELECT :tid, 'Bench Candidate ' || g,"
                "    'bench-' || g || '-' || :prefix || '@example.com',"
                "    'RECRUITER_ATTESTED', now(), now()"
                "  FROM generate_series(1, 10000) AS g"
                "  RETURNING id"
                "), numbered AS ("
                "  SELECT id, row_number() OVER () AS rn FROM inserted_cands"
                ")"
                " INSERT INTO cv_documents (tenant_id, candidate_id, storage_key, file_name,"
                "   mime_type, sha256, parse_status, embedding, embedding_model)"
                " SELECT :tid, id, 't/' || :tid || '/cv/b-' || rn || '.pdf',"
                "   'bench-' || rn || '.pdf', 'application/pdf', :prefix || '-' || rn,"
                "   'PARSED',"
                "   (ARRAY[cos(rn * 0.0003)::float4, sin(rn * 0.0003)::float4]"
                "    || array_fill(0.0::float4, ARRAY[1534]))::vector(1536),"
                "   :model"
                " FROM numbered"
            ),
            {
                "tid": bench_user.tenant_id,
                "prefix": uuid.uuid4().hex[:8],
                "model": EMBEDDING_MODEL,
            },
        )

    with owner_engine().begin() as conn:
        conn.execute(text("ANALYZE cv_documents"))
        conn.execute(text("ANALYZE candidates"))

    # Verify the query planner uses the HNSW index under ats_app + Forced RLS.
    with tenant_session(bench_user.tenant_id) as session:
        session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
        plan_lines = session.scalars(
            text(f"EXPLAIN {rediscovery._REDISCOVERY_QUERY.text}"),
            {
                "job_id": job_id,
                "job_embedding": query_vec,
                "embedding_model": EMBEDDING_MODEL,
                "limit": 50,
            },
        ).all()
    plan = "\n".join(plan_lines)
    assert "cv_documents_embedding_hnsw_idx" in plan, f"Expected HNSW index scan, got:\n{plan}"

    # Measure 20 runs and assert P95 <= 500 ms (NFR-PERF-07).
    timings_ms: list[float] = []
    for _ in range(20):
        start = time.perf_counter()
        with tenant_session(bench_user.tenant_id) as session:
            result = rediscovery.rediscover_candidates(
                session, bench_user.tenant_id, uuid.UUID(job_id), bench_user.id
            )
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        timings_ms.append(elapsed_ms)
        assert len(result.candidates) == 50

    timings_ms.sort()
    p95_ms = timings_ms[int(len(timings_ms) * 0.95) - 1]
    assert p95_ms <= 500.0, f"Rediscovery P95 {p95_ms:.1f} ms exceeded 500 ms ({timings_ms})"


class _SequentialLlm:
    """Fake LLM returning a sequence of replies or raising exceptions per call."""

    def __init__(self, responses: list[dict[str, Any] | Exception], model: str = MODEL) -> None:
        self.responses = list(responses)
        self.model = model
        self.calls = 0

    def structured(self, *args: Any, **kwargs: Any) -> LlmResult:
        self.calls += 1
        item = self.responses.pop(0) if self.responses else SCORED
        if isinstance(item, Exception):
            raise item
        return LlmResult(item, Usage(self.model, 120, 40, 0))


async def test_rediscovery_top_k_scoring_reranks_sse_stale_and_invariants(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enqueued: list[tuple[str, ...]] = []
    monkeypatch.setattr(rediscovery.score_candidate, "delay", lambda *args: enqueued.append(args))
    embedder = RecordingEmbedder(_unit_vector(0.0))
    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: embedder)

    job_id = make_job(recruiter, objects, confirmed=True)
    # 3 eligible candidates ordered by vector similarity: c1 (1.0) > c2 (cos 0.2) > c3 (cos 0.4).
    c1, cv1 = _insert_candidate_cv(
        recruiter,
        full_name="Nguyễn Cao Tương Đồng",
        email="c1@example.com",
        vector=_unit_vector(0.0),
        objects=objects,
    )
    c2, _cv2 = _insert_candidate_cv(
        recruiter,
        full_name="Trần Điểm Cao Nhất",
        email="c2@example.com",
        vector=_unit_vector(0.2),
        objects=objects,
    )
    c3, _cv3 = _insert_candidate_cv(
        recruiter,
        full_name="Lê Chưa Chấm",
        email="c3@example.com",
        vector=_unit_vector(0.4),
        objects=objects,
    )

    # Start scoring for Top 2 (c1 and c2); c3 stays unscored.
    resp = await client.post(
        f"/api/jobs/{job_id}/rediscovery/score",
        headers=recruiter.headers,
        json={"top_k": 2},
    )
    assert resp.status_code == 202
    assert resp.json() == {"job_id": job_id, "candidate_ids": [str(c1), str(c2)]}
    assert enqueued == [
        (str(recruiter.tenant_id), job_id, str(c1)),
        (str(recruiter.tenant_id), job_id, str(c2)),
    ]

    # While PENDING, a second scoring request is rejected with 409 and GET shows scoring_running.
    during = await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    assert during.status_code == 200
    assert during.json()["scoring_running"] is True
    assert [c["score"]["status"] if c["score"] else None for c in during.json()["candidates"]] == [
        "PENDING",
        "PENDING",
        None,
    ]
    conflict = await client.post(
        f"/api/jobs/{job_id}/rediscovery/score",
        headers=recruiter.headers,
        json={"top_k": 2},
    )
    assert conflict.status_code == 409

    # Subscribe to SSE events before running the worker tasks.
    published: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        events,
        "publish",
        lambda session, user_id, event_type, data: published.append((event_type, dict(data))),
    )

    low_scored = {
        **SCORED,
        "technical": {**SCORED["technical"], "grade": 2},
        "soft_skills": {**SCORED["soft_skills"], "grade": 2},
        "experience": {**SCORED["experience"], "grade": 2},
    }
    high_scored = {
        **SCORED,
        "technical": {**SCORED["technical"], "grade": 5},
        "soft_skills": {**SCORED["soft_skills"], "grade": 5},
        "experience": {**SCORED["experience"], "grade": 5},
    }
    llm = _SequentialLlm([low_scored, high_scored])
    monkeypatch.setattr(rediscovery, "llm_from_env", lambda model, **_: llm)

    # Run both worker tasks; redelivering the first is idempotent.
    first_args, second_args = enqueued[0], enqueued[1]
    rediscovery.score_candidate.apply(args=first_args).get()
    rediscovery.score_candidate.apply(args=first_args).get()  # idempotent redelivery
    rediscovery.score_candidate.apply(args=second_args).get()
    assert llm.calls == 2

    assert published == [
        (
            "rediscovery.result",
            {"job_id": job_id, "candidate_id": str(c1), "status": "SCORED"},
        ),
        (
            "rediscovery.result",
            {"job_id": job_id, "candidate_id": str(c2), "status": "SCORED"},
        ),
    ]

    # GET /rediscovery re-ranks SCORED first by total_score DESC (c2 > c1), then unscored (c3).
    after = (await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)).json()
    assert after["scoring_running"] is False
    ranked = after["candidates"]
    assert [c["candidate_id"] for c in ranked] == [str(c2), str(c1), str(c3)]
    assert ranked[0]["score"]["status"] == "SCORED"
    assert ranked[0]["score"]["total_score"] > ranked[1]["score"]["total_score"]
    assert ranked[0]["score"]["fit_gap_report"]["strengths"]
    assert ranked[0]["score"]["must_have_detail"]["matched"]
    assert ranked[0]["score"]["experience_detail"]["entries"] is not None
    assert ranked[0]["stale_score"] is False
    assert ranked[1]["stale_score"] is False
    assert ranked[2]["score"] is None
    assert ranked[2]["stale_score"] is False

    # Newer PARSED CV for c1 flips stale_score = True while keeping c1's existing score visible.
    _, newer_cv1 = _insert_candidate_cv(
        recruiter,
        full_name="Nguyễn Cao Tương Đồng",
        candidate_id=c1,
        vector=_unit_vector(0.0),
        file_name="c1-v2.docx",
        created_at_sql="now() + interval '1 minute'",
        objects=objects,
    )
    stale_view = (
        await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    ).json()["candidates"]
    c1_entry = next(c for c in stale_view if c["candidate_id"] == str(c1))
    assert c1_entry["cv_document_id"] == str(newer_cv1)
    assert c1_entry["score"]["cv_document_id"] == str(cv1)
    assert c1_entry["stale_score"] is True

    # AI Usage Ledger recorded SCORING and EMBEDDING against ref_type = 'rediscovery_score'.
    usage_features = query(
        recruiter,
        "SELECT feature, ref_type FROM ai_usage_entries"
        " WHERE ref_type = 'rediscovery_score' ORDER BY feature",
    )
    assert {"feature": "SCORING", "ref_type": "rediscovery_score"} in usage_features
    assert {"feature": "EMBEDDING", "ref_type": "rediscovery_score"} in usage_features
    assert sum(1 for r in usage_features if r["feature"] == "SCORING") == 2

    # Audit Log recorded job.rediscovery_scoring_started on the Job.
    tl = (await client.get(f"/api/jobs/{job_id}/timeline", headers=recruiter.headers)).json()[
        "items"
    ]
    assert tl[0]["action"] == "job.rediscovery_scoring_started"
    assert tl[0]["after"] == {"top_k": 2, "candidate_count": 2}

    # FR-A1.6 & FR-A0 invariant: ZERO Applications or email_messages created.
    assert query(recruiter, "SELECT id FROM applications") == []
    assert query(recruiter, "SELECT id FROM email_messages") == []

    # Re-scoring Top 2 upserts existing (job_id, candidate_id) rows without duplicating rows,
    # and picks newly added higher-similarity candidates rather than hiding them behind old scores.
    c_new_top, _ = _insert_candidate_cv(
        recruiter,
        full_name="Phạm Ứng Viên Mới Rất Khớp",
        email="newtop@example.com",
        vector=_unit_vector(0.01),
        objects=objects,
    )
    enqueued.clear()
    rescore = await client.post(
        f"/api/jobs/{job_id}/rediscovery/score",
        headers=recruiter.headers,
        json={"top_k": 2},
    )
    assert rescore.status_code == 202
    assert set(rescore.json()["candidate_ids"]) == {str(c1), str(c_new_top)}
    assert query(
        recruiter,
        "SELECT count(*) AS n FROM rediscovery_scores WHERE job_id = :jid",
        jid=job_id,
    ) == [{"n": 3}]


async def test_rediscovery_scoring_validation_guards_budget_and_agent_domain_service(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enqueued: list[tuple[str, ...]] = []
    monkeypatch.setattr(rediscovery.score_candidate, "delay", lambda *args: enqueued.append(args))
    monkeypatch.setattr(
        rediscovery, "embedder_from_env", lambda m, **_: RecordingEmbedder(_unit_vector(0.0))
    )

    # Validation: top_k outside 1..50 -> 422.
    confirmed_job = make_job(recruiter, objects, confirmed=True)
    for bad_k in (0, 51):
        assert (
            await client.post(
                f"/api/jobs/{confirmed_job}/rediscovery/score",
                headers=recruiter.headers,
                json={"top_k": bad_k},
            )
        ).status_code == 422

    # Unconfirmed Job -> 409.
    unconfirmed_job = make_job(recruiter, objects, confirmed=False)
    assert (
        await client.post(
            f"/api/jobs/{unconfirmed_job}/rediscovery/score", headers=recruiter.headers
        )
    ).status_code == 409

    # Empty Talent Pool -> 409.
    assert (
        await client.post(f"/api/jobs/{confirmed_job}/rediscovery/score", headers=recruiter.headers)
    ).status_code == 409

    # Seed one candidate.
    cand_id, _ = _insert_candidate_cv(
        recruiter, full_name="Candidate One", vector=_unit_vector(0.0), objects=objects
    )

    # Unpriced reasoning model -> 503.
    monkeypatch.setenv("LLM_REASONING_MODEL", "unpriced-reasoning")
    assert (
        await client.post(f"/api/jobs/{confirmed_job}/rediscovery/score", headers=recruiter.headers)
    ).status_code == 503
    monkeypatch.setenv("LLM_REASONING_MODEL", MODEL)

    # Uncalibrated embedding model threshold -> 503.
    monkeypatch.delitem(embedding.THRESHOLDS, EMBEDDING_MODEL)
    assert (
        await client.post(f"/api/jobs/{confirmed_job}/rediscovery/score", headers=recruiter.headers)
    ).status_code == 503
    monkeypatch.setitem(embedding.THRESHOLDS, EMBEDDING_MODEL, 0.9)

    # Exceeded monthly AI Budget -> 402 before inserting rows or enqueueing.
    set_tenant_limits(recruiter.tenant_id, budget_usd=Decimal("0.01"))
    budget_resp = await client.post(
        f"/api/jobs/{confirmed_job}/rediscovery/score", headers=recruiter.headers
    )
    assert budget_resp.status_code == 402
    assert enqueued == []
    assert query(recruiter, "SELECT id FROM rediscovery_scores") == []
    set_tenant_limits(recruiter.tenant_id, budget_usd=Decimal("10.00"))

    # Sync domain service for Agent `rediscover_candidates` tool with actor_type='AGENT'.
    assert "job.rediscovery_scoring_started" in audit.AGENT_ALLOWED_ACTIONS
    with tenant_session(recruiter.tenant_id) as session:
        queued = rediscovery.start_rediscovery_scoring(
            session,
            recruiter.tenant_id,
            uuid.UUID(confirmed_job),
            recruiter.id,
            actor_type="AGENT",
        )
    assert queued.candidate_ids == [cand_id]
    assert enqueued == [(str(recruiter.tenant_id), confirmed_job, str(cand_id))]

    tl = (
        await client.get(f"/api/jobs/{confirmed_job}/timeline", headers=recruiter.headers)
    ).json()["items"]
    assert tl[0]["action"] == "job.rediscovery_scoring_started"
    assert tl[0]["actor_type"] == "AGENT"
    assert tl[0]["after"] == {"top_k": 20, "candidate_count": 1}
    assert query(recruiter, "SELECT id FROM applications") == []


async def test_rediscovery_score_error_isolation_and_manual_retry(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enqueued: list[tuple[str, ...]] = []
    monkeypatch.setattr(rediscovery.score_candidate, "delay", lambda *args: enqueued.append(args))
    monkeypatch.setattr(
        rediscovery, "embedder_from_env", lambda m, **_: RecordingEmbedder(_unit_vector(0.0))
    )

    job_id = make_job(recruiter, objects, confirmed=True)
    c_transient, _ = _insert_candidate_cv(
        recruiter, full_name="Transient Fail", vector=_unit_vector(0.0), objects=objects
    )
    c_unusable, _ = _insert_candidate_cv(
        recruiter, full_name="Deterministic Fail", vector=_unit_vector(0.1), objects=objects
    )
    c_missing_file, _ = _insert_candidate_cv(
        recruiter, full_name="Missing File", vector=_unit_vector(0.15), objects=None
    )
    c_ok, _ = _insert_candidate_cv(
        recruiter, full_name="Succeeds", vector=_unit_vector(0.2), objects=objects
    )

    resp = await client.post(
        f"/api/jobs/{job_id}/rediscovery/score",
        headers=recruiter.headers,
        json={"top_k": 4},
    )
    assert resp.status_code == 202
    assert len(enqueued) == 4

    # 1. Transient error (retries exhausted in direct call) -> FAILED with LLM_UNAVAILABLE.
    await _redis().delete(*ai.breaker_keys())

    class _TransientLlm:
        def structured(self, *_a: Any, **_kw: Any) -> Any:
            raise TimeoutError("provider timeout")

    monkeypatch.setattr(rediscovery, "llm_from_env", lambda model, **_: _TransientLlm())
    rediscovery.score_candidate.apply(args=enqueued[0]).get()
    await _redis().delete(*ai.breaker_keys())

    # 2. Deterministic UnusableResponse -> FAILED with SCORING_FAILED, still billed.
    monkeypatch.setattr(rediscovery, "llm_from_env", lambda model, **_: UnusableLlm({}, MODEL))
    rediscovery.score_candidate.apply(args=enqueued[1]).get()

    # 3. Missing CV object in storage -> FAILED with READ_FAILED (non-retryable).
    rediscovery.score_candidate.apply(args=enqueued[2]).get()

    # 4. Normal success isolated from the failures above.
    monkeypatch.setattr(rediscovery, "llm_from_env", lambda model, **_: FakeLlm(SCORED, MODEL))
    rediscovery.score_candidate.apply(args=enqueued[3]).get()

    listed = (
        await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    ).json()["candidates"]
    # SCORED candidate (c_ok) ranks first; FAILED candidates follow by similarity.
    assert [c["candidate_id"] for c in listed] == [
        str(c_ok),
        str(c_transient),
        str(c_unusable),
        str(c_missing_file),
    ]
    by_id = {c["candidate_id"]: c["score"] for c in listed}
    assert by_id[str(c_ok)]["status"] == "SCORED"
    assert (by_id[str(c_transient)]["status"], by_id[str(c_transient)]["error_code"]) == (
        "FAILED",
        "LLM_UNAVAILABLE",
    )
    assert (by_id[str(c_unusable)]["status"], by_id[str(c_unusable)]["error_code"]) == (
        "FAILED",
        "SCORING_FAILED",
    )
    assert (by_id[str(c_missing_file)]["status"], by_id[str(c_missing_file)]["error_code"]) == (
        "FAILED",
        "READ_FAILED",
    )
    # Deterministic UnusableResponse still billed SCORING usage (FR-C1.4).
    billed_scoring = query(
        recruiter,
        "SELECT count(*) AS n FROM ai_usage_entries"
        " WHERE feature = 'SCORING' AND ref_type = 'rediscovery_score'",
    )
    assert billed_scoring == [{"n": 2}]

    # Retrying deterministic SCORING_FAILED, READ_FAILED, or SCORED -> 409; missing -> 404.
    assert (
        await client.post(
            f"/api/jobs/{job_id}/rediscovery/scores/{c_unusable}/retry", headers=recruiter.headers
        )
    ).status_code == 409
    assert (
        await client.post(
            f"/api/jobs/{job_id}/rediscovery/scores/{c_missing_file}/retry",
            headers=recruiter.headers,
        )
    ).status_code == 409
    assert (
        await client.post(
            f"/api/jobs/{job_id}/rediscovery/scores/{c_ok}/retry", headers=recruiter.headers
        )
    ).status_code == 409
    assert (
        await client.post(
            f"/api/jobs/{job_id}/rediscovery/scores/{uuid.uuid4()}/retry",
            headers=recruiter.headers,
        )
    ).status_code == 404

    # Retrying LLM_UNAVAILABLE checks AI Budget -> 402 when exceeded.
    enqueued.clear()
    set_tenant_limits(recruiter.tenant_id, budget_usd=Decimal("0.00"))
    assert (
        await client.post(
            f"/api/jobs/{job_id}/rediscovery/scores/{c_transient}/retry", headers=recruiter.headers
        )
    ).status_code == 402
    assert enqueued == []
    set_tenant_limits(recruiter.tenant_id, budget_usd=Decimal("10.00"))

    # Retrying LLM_UNAVAILABLE succeeds (202), records Audit Log, re-enqueues task.
    retried = await client.post(
        f"/api/jobs/{job_id}/rediscovery/scores/{c_transient}/retry", headers=recruiter.headers
    )
    assert retried.status_code == 202
    assert retried.json()["status"] == "PENDING"
    assert retried.json()["error_code"] is None
    assert enqueued == [(str(recruiter.tenant_id), job_id, str(c_transient))]

    tl = (await client.get(f"/api/jobs/{job_id}/timeline", headers=recruiter.headers)).json()[
        "items"
    ]
    assert tl[0]["action"] == "job.rediscovery_score_retried"
    assert tl[0]["before"] == {"status": "FAILED", "error_code": "LLM_UNAVAILABLE"}
    assert tl[0]["after"] == {
        "candidate_id": str(c_transient),
        "status": "PENDING",
        "error_code": None,
    }


@pytest.mark.cross_tenant
async def test_rediscovery_scoring_enforces_cross_tenant_rls_isolation(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rediscovery.score_candidate, "delay", lambda *args: None)
    monkeypatch.setattr(
        rediscovery, "embedder_from_env", lambda m, **_: RecordingEmbedder(_unit_vector(0.0))
    )
    other = make_user()

    job_a = make_job(recruiter, objects, confirmed=True)
    job_b = make_job(other, objects, confirmed=True)
    cand_a, _ = _insert_candidate_cv(
        recruiter, full_name="Tenant A Cand", vector=_unit_vector(0.0), objects=objects
    )
    assert (
        await client.post(
            f"/api/jobs/{job_a}/rediscovery/score",
            headers=recruiter.headers,
            json={"top_k": 5},
        )
    ).status_code == 202
    query(
        recruiter,
        "UPDATE rediscovery_scores SET status = 'FAILED', error_code = 'LLM_UNAVAILABLE'"
        " WHERE job_id = :jid RETURNING id",
        jid=job_a,
    )

    # Tenant B gets 404 on Tenant A's Job scoring and retry endpoints (SAD §4.3).
    assert (
        await client.post(
            f"/api/jobs/{job_a}/rediscovery/score", headers=other.headers, json={"top_k": 5}
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/jobs/{job_a}/rediscovery/scores/{cand_a}/retry", headers=other.headers
        )
    ).status_code == 404
    # Tenant B gets 404 trying to retry Tenant A's Candidate on Tenant B's Job.
    assert (
        await client.post(
            f"/api/jobs/{job_b}/rediscovery/scores/{cand_a}/retry", headers=other.headers
        )
    ).status_code == 404


async def test_rediscovery_async_job_embedding_respects_concurrency_and_breaker(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = make_job(recruiter, objects, confirmed=True)
    embedder = RecordingEmbedder(_unit_vector(0.0))
    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: embedder)
    await _redis().delete(*ai.breaker_keys())

    # Concurrency limit = 0 -> async job embedding returns 503 without calling Embedder.
    set_tenant_limits(recruiter.tenant_id, max_concurrency=0)
    assert (
        await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    ).status_code == 503
    assert embedder.calls == []
    set_tenant_limits(recruiter.tenant_id, max_concurrency=2)

    # Repeated transient errors open the provider circuit breaker and return 503.
    class _TransientEmbedder:
        model = EMBEDDING_MODEL

        def embed(self, texts: list[str]) -> EmbeddingResult:
            _ = texts
            raise TimeoutError("embedding timeout")

    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: _TransientEmbedder())
    for _ in range(ai.BREAKER_FAILURE_THRESHOLD):
        assert (
            await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
        ).status_code == 503

    assert (await client.get("/api/ai/status", headers=recruiter.headers)).json() == {
        "degraded": True
    }
    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: embedder)
    assert (
        await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    ).status_code == 503
    assert embedder.calls == []

    await _redis().delete(*ai.breaker_keys())
    ok = await client.get(f"/api/jobs/{job_id}/rediscovery", headers=recruiter.headers)
    assert ok.status_code == 200
    assert len(embedder.calls) == 1


async def test_embedding_budget_checks_and_audit_logs_across_uploads_apply_and_scoring(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _redis().flushdb()
    enqueued_uploads: list[tuple[str, ...]] = []
    enqueued_apply: list[tuple[str, ...]] = []
    monkeypatch.setattr(uploads.parse_cv, "delay", lambda *args: enqueued_uploads.append(args))
    monkeypatch.setattr(apply.parse_cv, "delay", lambda *args: enqueued_apply.append(args))
    monkeypatch.setattr(emails.send_email, "delay", lambda *args: None)

    job_id = make_job(recruiter, objects, confirmed=True)
    slug = f"apply-budget-{uuid.uuid4().hex[:8]}"
    query(
        recruiter,
        "UPDATE jobs SET status = 'PUBLISHED', public_apply_enabled = true,"
        "  public_slug = :slug WHERE id = :id RETURNING id",
        slug=slug,
        id=job_id,
    )

    # Seed 30-day average: CV_PARSE = $0.0000, EMBEDDING = $0.0500 so budget = $0.04 fails only
    # when EMBEDDING is included in pre-enqueue check.
    with tenant_session(recruiter.tenant_id) as session:
        session.execute(
            text(
                "INSERT INTO ai_usage_entries (tenant_id, user_id, feature, model,"
                "  input_tokens, output_tokens, cached_tokens, cost_usd, ref_type, ref_id)"
                " VALUES (:tid, :uid, 'CV_PARSE', 'test-model', 0, 0, 0, 0, 'seed', :rid),"
                "  (:tid, :uid, 'EMBEDDING', :emodel, 0, 0, 0, 0.05, 'seed', :rid)"
            ),
            {
                "tid": recruiter.tenant_id,
                "uid": recruiter.id,
                "emodel": EMBEDDING_MODEL,
                "rid": uuid.uuid4(),
            },
        )
    set_tenant_limits(recruiter.tenant_id, budget_usd=Decimal("0.04"))

    assert (
        await client.post(
            f"/api/jobs/{job_id}/uploads",
            headers=recruiter.headers,
            files=[("files", ("job-cv.docx", CV))],
            data={"consent_confirmed": "true"},
        )
    ).status_code == 402
    assert (
        await client.post(
            f"/api/apply/{slug}",
            data={"full_name": "Public User", "email": "pub@example.com", "consent": "true"},
            files={"file": ("pub.docx", CV)},
        )
    ).status_code == 402

    set_tenant_limits(recruiter.tenant_id, budget_usd=Decimal("10.00"))
    tp_resp = await client.post(
        "/api/talent-pool/uploads",
        headers=recruiter.headers,
        files=[("files", ("pool-audit.docx", CV))],
        data={"consent_confirmed": "true"},
    )
    assert tp_resp.status_code == 202
    batch_id = tp_resp.json()["batch_id"]
    [item_id] = tp_resp.json()["item_ids"]

    # If embedding fails deterministically after CV_PARSE, CV_PARSE usage is still recorded.
    class _BrokenEmbedder:
        model = EMBEDDING_MODEL

        def embed(self, texts: list[str]) -> EmbeddingResult:
            _ = texts
            raise RuntimeError("embedding failure")

    monkeypatch.setattr(uploads, "llm_from_env", lambda m, **_: FakeLlm(PROFILE))
    monkeypatch.setattr(rediscovery, "embedder_from_env", lambda m, **_: _BrokenEmbedder())
    uploads.parse_cv.apply(args=enqueued_uploads.pop(0)).get()
    assert query(
        recruiter,
        "SELECT count(*) AS n FROM ai_usage_entries"
        " WHERE feature = 'CV_PARSE' AND ref_type = 'upload_batch_item' AND ref_id = :iid",
        iid=item_id,
    ) == [{"n": 1}]

    # Mark retryable and retry Talent Pool item -> records talent_pool.cv_parse_retried audit row.
    query(
        recruiter,
        "UPDATE upload_batch_items SET status = 'FAILED', error_code = 'LLM_UNAVAILABLE'"
        " WHERE id = :id RETURNING id",
        id=item_id,
    )
    assert (
        await client.post(
            f"/api/talent-pool/uploads/items/{item_id}/retry", headers=recruiter.headers
        )
    ).status_code == 202
    tp_actions = [
        r["action"]
        for r in query(
            recruiter,
            "SELECT action FROM audit_logs"
            " WHERE entity_type = 'talent_pool' AND entity_id = :bid ORDER BY created_at, id",
            bid=batch_id,
        )
    ]
    assert tp_actions == ["talent_pool.cvs_uploaded", "talent_pool.cv_parse_retried"]


async def test_rediscovery_score_candidate_ids_and_us21_carryover_for_recruiter_and_reviewer(
    client: AsyncClient,
    recruiter: User,
    objects: dict[str, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enqueued: list[tuple[str, ...]] = []
    monkeypatch.setattr(rediscovery.score_candidate, "delay", lambda *args: enqueued.append(args))
    monkeypatch.setattr(
        rediscovery, "embedder_from_env", lambda m, **_: RecordingEmbedder(_unit_vector(0.0))
    )
    monkeypatch.setattr(rediscovery, "llm_from_env", lambda model, **_: FakeLlm(SCORED, MODEL))

    reviewer = make_user("REVIEWER", tenant_id=recruiter.tenant_id)
    job_id = make_job(recruiter, objects, confirmed=True)
    assert (
        await client.put(
            f"/api/jobs/{job_id}/reviewers",
            headers=recruiter.headers,
            json={"user_ids": [str(reviewer.id)]},
        )
    ).status_code == 200

    # Pre-existing UPLOAD Application already scored in an earlier COMPLETED Scoring Run.
    c_existing, cv_existing = _insert_candidate_cv(
        recruiter, full_name="Existing Applicant", email="exist@example.com", objects=objects
    )
    existing_app_id = query(
        recruiter,
        "INSERT INTO applications (tenant_id, job_id, candidate_id, cv_document_id, source, stage)"
        " VALUES (:tid, :jid, :cid, :cv, 'UPLOAD', 'APPLIED') RETURNING id",
        tid=recruiter.tenant_id,
        jid=job_id,
        cid=c_existing,
        cv=cv_existing,
    )[0]["id"]
    job_row = query(
        recruiter,
        "SELECT title, level, criteria, weight_technical, weight_soft_skills, weight_experience"
        " FROM jobs WHERE id = :id",
        id=job_id,
    )[0]
    run_id = query(
        recruiter,
        "INSERT INTO scoring_runs (tenant_id, job_id, trigger_mode, weights, criteria_snapshot,"
        "  model, embedding_model, prompt_version, rubric_version, status, created_by,"
        "  completed_at)"
        " VALUES (:tid, :jid, 'MANUAL', CAST(:w AS jsonb), CAST(:c AS jsonb), :m, :em,"
        "  :pv, :rv, 'COMPLETED', :uid, now()) RETURNING id",
        tid=recruiter.tenant_id,
        jid=job_id,
        w=json.dumps(
            {
                "technical": float(job_row["weight_technical"]),
                "soft_skills": float(job_row["weight_soft_skills"]),
                "experience": float(job_row["weight_experience"]),
            }
        ),
        c=json.dumps({**job_row["criteria"], "title": job_row["title"], "level": job_row["level"]}),
        m=MODEL,
        em=EMBEDDING_MODEL,
        pv=PROMPT_VERSION,
        rv=RUBRIC_VERSION,
        uid=recruiter.id,
    )[0]["id"]
    query(
        recruiter,
        "INSERT INTO score_results (tenant_id, scoring_run_id, application_id, cv_document_id,"
        "  status, total_score, attempts, enqueued_at)"
        " VALUES (:tid, :rid, :aid, :cv, 'SCORED', 70.0, 1, now()) RETURNING id",
        tid=recruiter.tenant_id,
        rid=run_id,
        aid=existing_app_id,
        cv=cv_existing,
    )

    # Talent Pool candidates: score only c_second via explicit candidate_ids list.
    c_first, _ = _insert_candidate_cv(
        recruiter, full_name="First Sim", vector=_unit_vector(0.0), objects=objects
    )
    c_second, _ = _insert_candidate_cv(
        recruiter, full_name="Chosen Target", vector=_unit_vector(0.3), objects=objects
    )
    # Invalid/missing candidate_id -> 404.
    assert (
        await client.post(
            f"/api/jobs/{job_id}/rediscovery/score",
            headers=recruiter.headers,
            json={"candidate_ids": [str(uuid.uuid4())]},
        )
    ).status_code == 404
    # Empty candidate_ids -> 422.
    assert (
        await client.post(
            f"/api/jobs/{job_id}/rediscovery/score",
            headers=recruiter.headers,
            json={"candidate_ids": []},
        )
    ).status_code == 422

    score_resp = await client.post(
        f"/api/jobs/{job_id}/rediscovery/score",
        headers=recruiter.headers,
        json={"candidate_ids": [str(c_second)]},
    )
    assert score_resp.status_code == 202
    assert score_resp.json()["candidate_ids"] == [str(c_second)]
    assert len(enqueued) == 1
    rediscovery.score_candidate.apply(args=enqueued.pop(0)).get()

    # Audit Log recorded SYSTEM rediscovery_score.scored on the rediscovery_scores row.
    score_audit = query(
        recruiter,
        "SELECT actor_type, action, after FROM audit_logs"
        " WHERE entity_type = 'rediscovery_score' ORDER BY created_at DESC LIMIT 1",
    )
    assert len(score_audit) == 1
    assert score_audit[0]["actor_type"] == "SYSTEM"
    assert score_audit[0]["action"] == "rediscovery_score.scored"
    assert score_audit[0]["after"]["status"] == "SCORED"

    # US 21: Adding c_second (SCORED) to Job carries score & Fit-Gap Report onto the Job's
    # Scoring Run and Kanban Applications without spending any additional AI usage.
    usage_before_add = query(recruiter, "SELECT count(*) AS n FROM ai_usage_entries")[0]["n"]
    added = await client.post(
        f"/api/jobs/{job_id}/rediscovery/applications",
        headers=recruiter.headers,
        json={"candidate_ids": [str(c_second)]},
    )
    assert added.status_code == 201
    new_app_id = added.json()["created"][0]["application_id"]
    assert (
        query(recruiter, "SELECT count(*) AS n FROM ai_usage_entries")[0]["n"] == usage_before_add
    )

    # Both Recruiter and assigned Reviewer immediately see total_score on /applications and
    # full Fit-Gap Report on /scoring-runs/latest alongside existing scored applications.
    for hdrs in (recruiter.headers, reviewer.headers):
        apps = (await client.get(f"/api/jobs/{job_id}/applications", headers=hdrs)).json()
        by_app = {a["id"]: a for a in apps}
        assert by_app[new_app_id]["source"] == "REDISCOVERY"
        assert by_app[new_app_id]["stage"] == "SCREENING"
        assert by_app[new_app_id]["total_score"] is not None

        latest = (await client.get(f"/api/jobs/{job_id}/scoring-runs/latest", headers=hdrs)).json()
        assert latest["id"] == str(run_id)
        results_by_app = {r["application_id"]: r for r in latest["results"]}
        assert str(existing_app_id) in results_by_app
        assert results_by_app[new_app_id]["status"] == "SCORED"
        assert results_by_app[new_app_id]["fit_gap_report"]["strengths"]
        assert results_by_app[new_app_id]["total_score"] == by_app[new_app_id]["total_score"]
    _ = c_first
