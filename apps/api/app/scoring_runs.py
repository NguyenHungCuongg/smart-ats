"""Score a Job's Applications in a Scoring Run and read their Fit-Gap Reports (FR-A1.3).

The API freezes the Job into a run with one PENDING score_results row per Application, then
enqueues `scoring_runs.score_application` for each once that commits (SAD §5.2). Each task
scores its row, finishes the run when no row is left PENDING and tells the Recruiter over SSE.
"""

import json
import logging
import os
import uuid
from collections.abc import Callable
from dataclasses import asdict
from datetime import date, datetime
from typing import Any, Literal

from celery.exceptions import TaskPredicate
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import ai, audit, events, outbox, storage, usage
from app.jobs import JobReader, LockedJob, Weights
from app.pipeline import Stage
from app.worker import tenant_task
from smart_ats_scoring.embedding import Embedder, EmbeddingResult, embedder_from_env, threshold
from smart_ats_scoring.extraction import ExtractionError, extract_text
from smart_ats_scoring.interview_questions import (
    INTERVIEW_QUESTIONS_PROMPT_VERSION,
)
from smart_ats_scoring.interview_questions import (
    generate_interview_questions as generate_questions,
)
from smart_ats_scoring.llm import UnusableResponse, Usage, is_transient_error, llm_from_env
from smart_ats_scoring.scoring import PROMPT_VERSION, RUBRIC_VERSION, score
from smart_ats_scoring.scoring import ScoreResult as ScoringOutput
from smart_ats_scoring.scoring import Weights as ScoringWeights

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/jobs")

# FR-A1.4: at most 20 SCORED Applications per interview-question generation request.
MAX_INTERVIEW_QUESTION_APPLICATIONS = 20
_INTERVIEW_Q_RETRYABLE_ERRORS: frozenset[str] = ai.RETRYABLE_ERRORS | {"STUCK"}

# A run runs until none of its rows is PENDING, however long that takes: beat's sweep fails a
# row whose task is lost for good (SAD §6), so no run blocks its Job forever. The one definition
# of a running run: POST and GET latest both use it.
_RUNNING = "r.status = 'RUNNING'"


_SCORE_RESULT_SELECT = (
    "SELECT s.application_id, c.full_name, a.stage, a.version, s.status, s.cv_document_id,"
    "  a.cv_document_id AS current_cv_document_id, s.technical_score,"
    "  s.soft_skills_score, s.experience_score, s.total_score, s.must_have_coverage,"
    "  s.must_have_detail, s.experience_detail, s.rubric_grades, s.fit_gap_report,"
    "  s.grounding_rate,"
    "  CASE WHEN jsonb_typeof(d.blind_profile->'anomalies') = 'array'"
    "    THEN d.blind_profile->'anomalies' ELSE CAST('[]' AS jsonb) END AS anomalies,"
    "  s.error_code,"
    "  CASE WHEN q.id IS NULL THEN NULL ELSE jsonb_build_object("
    "    'status', q.status, 'model', q.model, 'prompt_version', q.prompt_version,"
    "    'created_at', q.created_at, 'error_code', q.error_code, 'questions', q.questions"
    "  ) END AS interview_questions"
    " FROM score_results s JOIN applications a ON a.id = s.application_id"
    "  JOIN candidates c ON c.id = a.candidate_id"
    "  JOIN cv_documents d ON d.id = s.cv_document_id"
    "  LEFT JOIN interview_question_sets q ON q.score_result_id = s.id"
)


class RunCreated(BaseModel):
    run_id: uuid.UUID


class InterviewQuestionItem(BaseModel):
    target_type: Literal["GAP", "SOFT_SKILL_CLAIM"]
    target_text: str
    question: str
    purpose: str
    follow_up: str
    good_answer_signals: str


class InterviewQuestionSetOut(BaseModel):
    status: Literal["PENDING", "SUCCEEDED", "FAILED"]
    model: str
    prompt_version: str
    created_at: datetime
    error_code: str | None
    questions: list[InterviewQuestionItem] | None


class InterviewQuestionsRequest(BaseModel):
    application_ids: list[uuid.UUID]

    @field_validator("application_ids")
    @classmethod
    def _validate_application_ids(cls, value: list[uuid.UUID]) -> list[uuid.UUID]:
        if not (1 <= len(value) <= MAX_INTERVIEW_QUESTION_APPLICATIONS):
            raise ValueError(
                f"Choose between 1 and {MAX_INTERVIEW_QUESTION_APPLICATIONS} Applications"
            )
        if len(set(value)) != len(value):
            raise ValueError("Duplicate application_ids are not allowed")
        return value


class InterviewQuestionsQueued(BaseModel):
    run_id: uuid.UUID
    application_ids: list[uuid.UUID]


class ScoreResult(BaseModel):
    application_id: uuid.UUID
    full_name: str | None
    stage: Stage
    version: int
    status: Literal["PENDING", "SCORED", "FAILED"]
    # The CV scored, and the Application's CV now: they differ once a new CV replaced it.
    cv_document_id: uuid.UUID
    current_cv_document_id: uuid.UUID
    technical_score: float | None
    soft_skills_score: float | None
    experience_score: float | None
    total_score: float | None
    must_have_coverage: float | None
    # `matched` and `missing`, plus from v1 `matches`: how each must-have matched.
    must_have_detail: dict[str, Any] | None
    # From v1: the months of each work_history entry, their total and the unreadable ones.
    experience_detail: dict[str, Any] | None
    rubric_grades: dict[str, Any] | None
    fit_gap_report: dict[str, Any] | None
    grounding_rate: float | None
    anomalies: list[str]
    error_code: str | None
    interview_questions: InterviewQuestionSetOut | None = None


class ScoringRun(BaseModel):
    id: uuid.UUID
    status: Literal["RUNNING", "COMPLETED", "PARTIAL"]
    # Whether the run still blocks a new one, by the rule POST applies.
    running: bool
    weights: Weights
    model: str
    # None for a run scored by v0.
    embedding_model: str | None
    prompt_version: str
    rubric_version: str
    created_at: datetime
    completed_at: datetime | None
    results: list[ScoreResult]


@router.post("/{job_id}/scoring-runs", status_code=status.HTTP_202_ACCEPTED)
async def create(job_id: uuid.UUID, auth: LockedJob) -> RunCreated:
    """Score every Application the Job has now; the scoring runs on queue llm."""
    # LockedJob's row lock makes concurrent requests take turns, so only one passes the running
    # check.
    confirmed = await auth.db.scalar(
        text("SELECT criteria_confirmed_at IS NOT NULL FROM jobs WHERE id = :id"), {"id": job_id}
    )
    # A statement of its own, so its snapshot is taken after the lock and sees the run that
    # the request it waited for committed.
    checks = (
        await auth.db.execute(
            text(
                "SELECT (SELECT count(*) FROM applications WHERE job_id = :id) AS applications,"
                f"  EXISTS (SELECT 1 FROM scoring_runs r WHERE job_id = :id AND {_RUNNING})"
                "    AS running"
            ),
            {"id": job_id},
        )
    ).one()
    if not confirmed:
        raise HTTPException(status.HTTP_409_CONFLICT, "Confirm the Job's criteria first")
    if not checks.applications:
        raise HTTPException(status.HTTP_409_CONFLICT, "The Job has no Applications to score")
    if checks.running:
        raise HTTPException(status.HTTP_409_CONFLICT, "The Job is already being scored")
    model = os.environ["LLM_REASONING_MODEL"]
    embedding_model = os.environ["EMBEDDING_MODEL"]
    # Server configuration errors.
    if not (usage.priced(model) and usage.priced(embedding_model)):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The AI model has no price in the ledger"
        )
    if threshold(embedding_model) is None:
        log.error("no similarity threshold for model %s in THRESHOLDS", embedding_model)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The embedding model has no similarity threshold"
        )
    await usage.check_budget(
        auth.db, {"SCORING": checks.applications, "EMBEDDING": checks.applications}
    )

    run_id: uuid.UUID = (
        await auth.db.execute(
            text(
                "INSERT INTO scoring_runs (tenant_id, job_id, trigger_mode, weights,"
                "  criteria_snapshot, model, embedding_model, prompt_version, rubric_version,"
                "  status, created_by)"
                " SELECT tenant_id, id, 'MANUAL',"
                "  jsonb_build_object('technical', weight_technical,"
                "    'soft_skills', weight_soft_skills, 'experience', weight_experience),"
                # Title and level too: the Experience rubric weighs the level.
                "  criteria || jsonb_build_object('title', title, 'level', level),"
                "  :model, :embedding_model, :prompt_version, :rubric_version, 'RUNNING',"
                "  :user_id"
                " FROM jobs WHERE id = :id RETURNING id"
            ),
            {
                "id": job_id,
                "model": model,
                "embedding_model": embedding_model,
                "prompt_version": PROMPT_VERSION,
                "rubric_version": RUBRIC_VERSION,
                "user_id": auth.user_id,
            },
        )
    ).scalar_one()
    application_ids = (
        await auth.db.scalars(
            text(
                "INSERT INTO score_results (tenant_id, scoring_run_id, application_id,"
                "  cv_document_id, status, attempts, enqueued_at)"
                " SELECT tenant_id, :run_id, id, cv_document_id, 'PENDING', 1, now()"
                " FROM applications WHERE job_id = :job_id RETURNING application_id"
            ),
            {"run_id": run_id, "job_id": job_id},
        )
    ).all()

    await audit.arecord(
        auth.db,
        actor_type="USER",
        actor_user_id=auth.user_id,
        action="job.scoring_run_started",
        entity_id=job_id,
        after={"scoring_run_id": str(run_id), "application_count": len(application_ids)},
        ip=auth.ip,
    )
    outbox.enqueue_after_commit(
        auth.db,
        score_application,
        *[(str(auth.tenant_id), str(run_id), str(id)) for id in application_ids],
    )
    return RunCreated(run_id=run_id)


@router.post(
    "/{job_id}/scoring-runs/{run_id}/results/{application_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_result(
    job_id: uuid.UUID, run_id: uuid.UUID, application_id: uuid.UUID, auth: LockedJob
) -> ScoreResult:
    """Re-enqueue one failed score result whose failure was a transient AI outage."""
    row = (
        await auth.db.execute(
            text(
                "SELECT s.id, s.status, s.error_code"
                " FROM score_results s JOIN scoring_runs r ON r.id = s.scoring_run_id"
                " WHERE s.scoring_run_id = :run_id AND s.application_id = :application_id"
                "  AND r.job_id = :job_id FOR UPDATE OF s"
            ),
            {"run_id": run_id, "application_id": application_id, "job_id": job_id},
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Score result not found")
    other_running = await auth.db.scalar(
        text(
            f"SELECT EXISTS (SELECT 1 FROM scoring_runs r"
            f" WHERE r.job_id = :job_id AND r.id <> :run_id AND {_RUNNING})"
        ),
        {"job_id": job_id, "run_id": run_id},
    )
    if other_running:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Another Scoring Run is already running for this Job"
        )
    if row.status != "FAILED" or row.error_code not in ai.RETRYABLE_ERRORS:
        raise HTTPException(status.HTTP_409_CONFLICT, "The score result cannot be retried")
    await usage.check_budget(auth.db, {"SCORING": 1, "EMBEDDING": 1})
    await auth.db.execute(
        text(
            "UPDATE score_results SET status = 'PENDING', error_code = NULL,"
            "  attempts = 1, enqueued_at = now() WHERE id = :id"
        ),
        {"id": row.id},
    )
    await auth.db.execute(
        text("UPDATE scoring_runs SET status = 'RUNNING', completed_at = NULL WHERE id = :id"),
        {"id": run_id},
    )
    await audit.arecord(
        auth.db,
        actor_type="USER",
        actor_user_id=auth.user_id,
        action="application.score_retried",
        entity_id=application_id,
        before={"status": row.status, "error_code": row.error_code},
        after={"scoring_run_id": str(run_id), "status": "PENDING", "error_code": None},
        ip=auth.ip,
    )
    outbox.enqueue_after_commit(
        auth.db,
        score_application,
        (str(auth.tenant_id), str(run_id), str(application_id)),
    )
    refreshed = (
        await auth.db.execute(
            text(f"{_SCORE_RESULT_SELECT} WHERE s.id = :id"),
            {"id": row.id},
        )
    ).one()
    return ScoreResult(**refreshed._mapping)


@router.post(
    "/{job_id}/scoring-runs/{run_id}/interview-questions",
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_interview_questions(
    job_id: uuid.UUID,
    run_id: uuid.UUID,
    body: InterviewQuestionsRequest,
    auth: LockedJob,
) -> InterviewQuestionsQueued:
    """Queue personalized 4-part STAR interview questions for 1..20 SCORED Applications."""
    run_exists = await auth.db.scalar(
        text("SELECT 1 FROM scoring_runs WHERE id = :run_id AND job_id = :job_id"),
        {"run_id": run_id, "job_id": job_id},
    )
    if run_exists is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Scoring Run not found")

    rows = (
        await auth.db.execute(
            text(
                "SELECT s.id, s.application_id, s.status, q.status AS iq_status"
                " FROM score_results s"
                " LEFT JOIN interview_question_sets q ON q.score_result_id = s.id"
                " WHERE s.scoring_run_id = :run_id"
                "  AND s.application_id = ANY(:application_ids)"
                " FOR UPDATE OF s"
            ),
            {"run_id": run_id, "application_ids": body.application_ids},
        )
    ).all()
    by_app = {row.application_id: row for row in rows}
    if len(by_app) != len(body.application_ids):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "One or more Applications were not found in this Scoring Run",
        )
    if any(row.status != "SCORED" for row in rows):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Interview questions can only be generated for SCORED Applications",
        )
    if any(row.iq_status == "PENDING" for row in rows):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Interview questions are already being generated for one or more Applications",
        )

    model = os.environ["LLM_REASONING_MODEL"]
    if not usage.priced(model):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The AI model has no price in the ledger"
        )
    await usage.check_budget(auth.db, {"INTERVIEW_Q": len(body.application_ids)})

    score_result_ids = [by_app[app_id].id for app_id in body.application_ids]
    await auth.db.execute(
        text(
            "INSERT INTO interview_question_sets ("
            "  tenant_id, score_result_id, status, questions, model, prompt_version,"
            "  error_code, attempts, enqueued_at, created_by, created_at, updated_at"
            ")"
            " SELECT :tenant_id, sr_id, 'PENDING', NULL, :model, :prompt_version,"
            "   NULL, 1, now(), :user_id, now(), now()"
            " FROM unnest(CAST(:score_result_ids AS uuid[])) AS sr_id"
            " ON CONFLICT (score_result_id) DO UPDATE SET"
            "  status = 'PENDING',"
            "  questions = NULL,"
            "  model = EXCLUDED.model,"
            "  prompt_version = EXCLUDED.prompt_version,"
            "  error_code = NULL,"
            "  attempts = 1,"
            "  enqueued_at = now(),"
            "  created_by = EXCLUDED.created_by,"
            "  updated_at = now()"
        ),
        {
            "tenant_id": auth.tenant_id,
            "score_result_ids": score_result_ids,
            "model": model,
            "prompt_version": INTERVIEW_QUESTIONS_PROMPT_VERSION,
            "user_id": auth.user_id,
        },
    )
    await audit.arecord(
        auth.db,
        actor_type="USER",
        actor_user_id=auth.user_id,
        action="job.interview_questions_requested",
        entity_id=job_id,
        after={
            "scoring_run_id": str(run_id),
            "application_count": len(body.application_ids),
        },
        ip=auth.ip,
    )
    outbox.enqueue_after_commit(
        auth.db,
        generate_interview_questions,
        *[(str(auth.tenant_id), str(sr_id)) for sr_id in score_result_ids],
    )
    return InterviewQuestionsQueued(run_id=run_id, application_ids=body.application_ids)


@router.post(
    "/{job_id}/scoring-runs/{run_id}/results/{application_id}/interview-questions/retry",
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_interview_questions(
    job_id: uuid.UUID, run_id: uuid.UUID, application_id: uuid.UUID, auth: LockedJob
) -> ScoreResult:
    """Re-enqueue one failed interview question set whose failure was transient or stuck."""
    row = (
        await auth.db.execute(
            text(
                "SELECT q.id, q.score_result_id, q.status, q.error_code, q.model"
                " FROM interview_question_sets q"
                " JOIN score_results s ON s.id = q.score_result_id"
                " JOIN scoring_runs r ON r.id = s.scoring_run_id"
                " WHERE s.scoring_run_id = :run_id AND s.application_id = :application_id"
                "  AND r.job_id = :job_id FOR UPDATE OF q"
            ),
            {"run_id": run_id, "application_id": application_id, "job_id": job_id},
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Interview questions not found")
    if row.status != "FAILED" or row.error_code not in _INTERVIEW_Q_RETRYABLE_ERRORS:
        raise HTTPException(status.HTTP_409_CONFLICT, "The interview questions cannot be retried")
    if not usage.priced(row.model):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The AI model has no price in the ledger"
        )
    await usage.check_budget(auth.db, {"INTERVIEW_Q": 1})
    await auth.db.execute(
        text(
            "UPDATE interview_question_sets SET status = 'PENDING', questions = NULL,"
            "  error_code = NULL, attempts = 1, enqueued_at = now(), created_by = :user_id,"
            "  updated_at = now() WHERE id = :id"
        ),
        {"id": row.id, "user_id": auth.user_id},
    )
    await audit.arecord(
        auth.db,
        actor_type="USER",
        actor_user_id=auth.user_id,
        action="application.interview_questions_retried",
        entity_id=application_id,
        before={"status": row.status, "error_code": row.error_code},
        after={"scoring_run_id": str(run_id), "status": "PENDING", "error_code": None},
        ip=auth.ip,
    )
    outbox.enqueue_after_commit(
        auth.db,
        generate_interview_questions,
        (str(auth.tenant_id), str(row.score_result_id)),
    )
    refreshed = (
        await auth.db.execute(
            text(f"{_SCORE_RESULT_SELECT} WHERE s.id = :id"),
            {"id": row.score_result_id},
        )
    ).one()
    return ScoreResult(**refreshed._mapping)


@router.get("/{job_id}/scoring-runs/latest")
async def latest(job_id: uuid.UUID, auth: JobReader) -> ScoringRun:
    """The Job's newest run with its results; 404 for a Job never scored."""
    run = (
        await auth.db.execute(
            text(
                "SELECT r.id, r.status, r.weights, r.model, r.embedding_model,"
                "  r.prompt_version, r.rubric_version,"
                f"  r.created_at, r.completed_at, {_RUNNING} AS running"
                " FROM scoring_runs r WHERE r.job_id = :job_id"
                " ORDER BY r.created_at DESC, r.id DESC LIMIT 1"
            ),
            {"job_id": job_id},
        )
    ).one_or_none()
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The Job has no Scoring Run")
    results = await auth.db.execute(
        text(
            f"{_SCORE_RESULT_SELECT}"
            " WHERE s.scoring_run_id = :run_id"
            " ORDER BY s.total_score DESC NULLS LAST, a.created_at DESC, s.application_id"
        ),
        {"run_id": run.id},
    )
    fields = dict(run._mapping)
    # Stored as fractions, sent in whole percent like a Job's weights.
    weights = Weights(**{axis: round(share * 100) for axis, share in fields.pop("weights").items()})
    return ScoringRun(
        **fields, weights=weights, results=[ScoreResult(**row._mapping) for row in results]
    )


class BilledEmbedder:
    """An Embedder that bills each call as it returns: the LLM call after it may fail, and the
    embedding is billed all the same (FR-C1.4)."""

    def __init__(self, embedder: Embedder, bill: Callable[[Usage], None]) -> None:
        self.model = embedder.model
        self.embedder, self.bill = embedder, bill

    def embed(self, texts: list[str]) -> EmbeddingResult:
        result = self.embedder.embed(texts)
        self.bill(result.usage)
        return result


def scored_update_params(row_id: uuid.UUID, result: ScoringOutput) -> dict[str, Any]:
    """Column values shared when persisting a SCORED output to score or rediscovery rows."""
    coverage = result.coverage
    return {
        "id": row_id,
        "technical": result.technical,
        "soft_skills": result.soft_skills,
        "experience": result.experience,
        "total": result.total,
        "coverage": coverage.ratio,
        "detail": json.dumps(coverage.detail),
        "timeline": json.dumps(asdict(result.timeline)),
        "rubric": json.dumps(result.rubric),
        "report": json.dumps(result.fit_gap_report),
        "grounding": result.grounding_rate,
    }


def execute_scoring_call(
    session: Session,
    tenant_id: uuid.UUID,
    row: Any,
    *,
    as_of: date,
    ref_type: str,
    llm_factory: Callable[..., Any],
    embedder_factory: Callable[..., Any],
) -> tuple[ScoringOutput | None, str | None]:
    """Extract documents, run `smart_ats_scoring.scoring.score` under `ai.llm_call`, and bill."""
    try:
        # The source texts are not stored: extract_text is deterministic and calls no LLM,
        # so reading the files again gives the texts the parses saw.
        cv_text = extract_text(storage.get(row.cv_key))
        jd_text = extract_text(storage.get(row.jd_key)) if row.jd_key else ""
    except ExtractionError as e:
        return None, e.code
    except Exception:
        log.exception("reading the documents of %s %s failed", ref_type, row.id)
        return None, "READ_FAILED"

    try:
        llm = llm_factory(row.model, max_retries=0)
        embedder = embedder_factory(row.embedding_model, max_retries=0)
        with ai.llm_call(session, tenant_id):
            result = score(
                row.criteria_snapshot,
                row.parsed_profile,
                cv_text,
                jd_text,
                llm,
                BilledEmbedder(
                    embedder,
                    lambda embedding_usage: usage.record(
                        session, row.created_by, "EMBEDDING", embedding_usage, ref_type, row.id
                    ),
                ),
                as_of,
                ScoringWeights(**row.weights),
            )
    except TaskPredicate:
        raise
    except Exception as e:
        if is_transient_error(e):
            log.warning("transient error scoring %s %s: %s", ref_type, row.id, type(e).__name__)
            return None, ai.retry_transient_error(e)
        # The traceback may hold provider details: it goes to the log, the row gets a code.
        log.exception("scoring %s %s failed", ref_type, row.id)
        if isinstance(e, UnusableResponse):
            # Billed all the same (FR-C1.4).
            usage.record(session, row.created_by, "SCORING", e.usage, ref_type, row.id)
        return None, "SCORING_FAILED"

    usage.record(session, row.created_by, "SCORING", result.usage, ref_type, row.id)
    return result, None


@tenant_task(
    name="scoring_runs.score_application",
    queue="llm",
    max_retries=len(ai.RETRY_BACKOFF_SECONDS),
)
def score_application(
    tenant_id: uuid.UUID, session: Session, run_id: str, application_id: str
) -> None:
    """Score one Application on the CV and Job frozen into its run (FR-A1.3, SAD §5.2)."""
    # ponytail: the row lock and the transaction stay open through the LLM call, as in
    # jobs.parse; split into claim / call / write transactions if connections run short.
    row = session.execute(
        text(
            "SELECT s.id, r.job_id, r.criteria_snapshot, r.weights, r.model,"
            "  r.embedding_model, r.created_at AS run_created_at, r.created_by,"
            "  d.parsed_profile, d.storage_key AS cv_key, j.jd_document_key AS jd_key"
            " FROM score_results s JOIN scoring_runs r ON r.id = s.scoring_run_id"
            "  JOIN cv_documents d ON d.id = s.cv_document_id JOIN jobs j ON j.id = r.job_id"
            " WHERE s.scoring_run_id = :run_id AND s.application_id = :application_id"
            "  AND s.status = 'PENDING' FOR UPDATE OF s"
        ),
        {"run_id": run_id, "application_id": application_id},
    ).one_or_none()
    if row is None:
        return  # redelivered (acks_late) after it finished
    result, error = execute_scoring_call(
        session,
        tenant_id,
        row,
        # The same "nay" for every result of the run, whenever its task runs.
        as_of=row.run_created_at.date(),
        ref_type="score_result",
        llm_factory=llm_from_env,
        embedder_factory=embedder_from_env,
    )

    if error is None and result is not None:
        session.execute(
            text(
                "UPDATE score_results SET status = 'SCORED', technical_score = :technical,"
                "  soft_skills_score = :soft_skills, experience_score = :experience,"
                "  total_score = :total, must_have_coverage = :coverage,"
                "  must_have_detail = CAST(:detail AS jsonb),"
                "  experience_detail = CAST(:timeline AS jsonb),"
                "  rubric_grades = CAST(:rubric AS jsonb),"
                "  fit_gap_report = CAST(:report AS jsonb), grounding_rate = :grounding,"
                "  error_code = NULL"
                " WHERE id = :id"
            ),
            scored_update_params(row.id, result),
        )
        audit.record(
            session,
            actor_type="SYSTEM",
            action="application.scored",
            entity_id=uuid.UUID(application_id),
            before={"status": "PENDING"},
            after={
                "scoring_run_id": run_id,
                "status": "SCORED",
                "total_score": result.total,
            },
        )
        _finished(session, row.created_by, row.job_id, run_id, application_id, "SCORED")
    else:
        fail_result(
            session,
            row.id,
            row.created_by,
            row.job_id,
            run_id,
            application_id,
            error or "SCORING_FAILED",
        )


def fail_result(
    session: Session,
    result_id: uuid.UUID,
    user_id: uuid.UUID,
    job_id: uuid.UUID,
    run_id: str,
    application_id: str,
    error: str,
) -> None:
    """End a score result as FAILED with error, finishing its run if it was the last."""
    session.execute(
        text("UPDATE score_results SET status = 'FAILED', error_code = :code WHERE id = :id"),
        {"id": result_id, "code": error},
    )
    audit.record(
        session,
        actor_type="SYSTEM",
        action="application.scored",
        entity_id=uuid.UUID(application_id),
        before={"status": "PENDING"},
        after={
            "scoring_run_id": run_id,
            "status": "FAILED",
            "error_code": error,
        },
    )
    _finished(session, user_id, job_id, run_id, application_id, "FAILED")


def _finished(
    session: Session,
    user_id: uuid.UUID,
    job_id: uuid.UUID,
    run_id: str,
    application_id: str,
    status: Literal["SCORED", "FAILED"],
) -> None:
    outbox.complete_parent(
        session,
        "scoring_runs",
        run_id,
        "score_results",
        "scoring_run_id",
        "completed_at = now(), status = CASE WHEN EXISTS ("
        "  SELECT 1 FROM score_results WHERE scoring_run_id = :id AND status = 'FAILED')"
        "  THEN 'PARTIAL' ELSE 'COMPLETED' END",
    )
    events.publish(
        session,
        user_id,
        "scoring.result",
        {
            "job_id": str(job_id),
            "run_id": run_id,
            "application_id": application_id,
            "status": status,
        },
    )


@tenant_task(
    name="scoring_runs.generate_interview_questions",
    queue="llm",
    max_retries=len(ai.RETRY_BACKOFF_SECONDS),
)
def generate_interview_questions(
    tenant_id: uuid.UUID, session: Session, score_result_id: str
) -> None:
    """Generate 4-part STAR interview questions for one SCORED Application (FR-A1.4)."""
    row = session.execute(
        text(
            "SELECT q.id, q.score_result_id, q.model, q.created_by,"
            "  s.scoring_run_id, s.application_id, s.fit_gap_report, s.rubric_grades,"
            "  r.job_id, r.criteria_snapshot,"
            "  d.blind_profile, d.parsed_profile"
            " FROM interview_question_sets q"
            " JOIN score_results s ON s.id = q.score_result_id"
            " JOIN scoring_runs r ON r.id = s.scoring_run_id"
            " JOIN cv_documents d ON d.id = s.cv_document_id"
            " WHERE q.score_result_id = :score_result_id AND q.status = 'PENDING'"
            " FOR UPDATE OF q"
        ),
        {"score_result_id": score_result_id},
    ).one_or_none()
    if row is None:
        return  # redelivered (acks_late) after it finished

    profile = row.blind_profile if row.blind_profile is not None else row.parsed_profile
    error = None
    generated = None
    if profile is None or row.fit_gap_report is None:
        error = "QUESTION_GEN_FAILED"
    else:
        try:
            llm = llm_from_env(row.model, max_retries=0)
            with ai.llm_call(session, tenant_id):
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
                log.warning(
                    "transient error generating interview questions for score result %s: %s",
                    row.score_result_id,
                    type(e).__name__,
                )
                error = ai.retry_transient_error(e)
            else:
                log.exception(
                    "generating interview questions for score result %s failed",
                    row.score_result_id,
                )
                error = "QUESTION_GEN_FAILED"
                if isinstance(e, UnusableResponse):
                    usage.record(
                        session,
                        row.created_by,
                        "INTERVIEW_Q",
                        e.usage,
                        "interview_question_set",
                        row.id,
                    )

    if error is None and generated is not None:
        usage.record(
            session,
            row.created_by,
            "INTERVIEW_Q",
            generated.usage,
            "interview_question_set",
            row.id,
        )
        session.execute(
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
            session,
            actor_type="SYSTEM",
            action="application.interview_questions_generated",
            entity_id=row.application_id,
            before={"status": "PENDING"},
            after={
                "scoring_run_id": str(row.scoring_run_id),
                "status": "SUCCEEDED",
                "question_count": len(generated.questions),
            },
        )
        _questions_finished(
            session,
            row.created_by,
            row.job_id,
            row.scoring_run_id,
            row.application_id,
            "SUCCEEDED",
        )
    else:
        fail_interview_questions(
            session,
            row.id,
            row.created_by,
            row.job_id,
            row.scoring_run_id,
            row.application_id,
            error or "QUESTION_GEN_FAILED",
        )


def fail_interview_questions(
    session: Session,
    question_set_id: uuid.UUID,
    user_id: uuid.UUID,
    job_id: uuid.UUID,
    run_id: uuid.UUID,
    application_id: uuid.UUID,
    error: str,
) -> None:
    """End an interview question set as FAILED with error, recording Audit Log and SSE."""
    session.execute(
        text(
            "UPDATE interview_question_sets"
            " SET status = 'FAILED', questions = NULL, error_code = :code, updated_at = now()"
            " WHERE id = :id"
        ),
        {"id": question_set_id, "code": error},
    )
    audit.record(
        session,
        actor_type="SYSTEM",
        action="application.interview_questions_generated",
        entity_id=application_id,
        before={"status": "PENDING"},
        after={
            "scoring_run_id": str(run_id),
            "status": "FAILED",
            "error_code": error,
        },
    )
    _questions_finished(session, user_id, job_id, run_id, application_id, "FAILED")


def _questions_finished(
    session: Session,
    user_id: uuid.UUID,
    job_id: uuid.UUID,
    run_id: uuid.UUID,
    application_id: uuid.UUID,
    status: Literal["SUCCEEDED", "FAILED"],
) -> None:
    events.publish(
        session,
        user_id,
        "scoring.questions",
        {
            "job_id": str(job_id),
            "run_id": str(run_id),
            "application_id": str(application_id),
            "status": status,
        },
    )
