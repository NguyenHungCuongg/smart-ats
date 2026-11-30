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

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app import apply, emails, rediscovery, storage, uploads
from app.auth import _redis
from app.db import tenant_session
from app.main import app
from smart_ats_scoring import pricing
from smart_ats_scoring.embedding import DIMENSIONS, EmbeddingResult
from smart_ats_scoring.llm import Usage
from tests.test_jobs import CONFIRMATION, FakeLlm, User, make_user
from tests.test_scoring_runs import EMBEDDING_MODEL, calibrate_embedding, make_job, query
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
    monkeypatch.setitem(
        pricing.PRICES, "test-model", pricing.Price(Decimal("1"), Decimal("0.5"), Decimal("2"))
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
) -> tuple[uuid.UUID, uuid.UUID]:
    """Insert a Candidate (or reuse candidate_id) and one CV Document directly as ats_app."""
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
                "key": f"t/{user.tenant_id}/cv/{uuid.uuid4()}.pdf",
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
