"""Smart Recruitment Agent runner for Experiment 3 (docs/EVAL/experiment_plan.md §6).

Adapts the real shared LangGraph `StateGraph` (`smart_ats_scoring.campaign_agent`) to run
against the 12 Experiment 3 scenarios (`scenarios/experiment3-v1.json`) with an in-memory ATS
simulator (`MemorySaver` checkpointer, simulated ATS tables + append-only `audit_logs`) and
checks every FR-A0 invariant on both table state and `audit_logs` before Recruiter Decision.
"""

from __future__ import annotations

import copy
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from langgraph.checkpoint.memory import MemorySaver

from smart_ats_eval.experiment3 import CampaignRun
from smart_ats_eval.scenarios import ACTION_TOOLS, Scenario
from smart_ats_scoring import parsing, scoring
from smart_ats_scoring.campaign_agent import (
    REDISCOVERY_MIN_SIMILARITY,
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
from smart_ats_scoring.embedding import (
    Embedder,
    cv_embedding_text,
    job_embedding_text,
    threshold,
)
from smart_ats_scoring.interview_questions import generate_interview_questions
from smart_ats_scoring.llm import Llm, UnusableResponse
from smart_ats_scoring.pricing import cost
from smart_ats_scoring.scoring import Weights
from smart_ats_scoring.whatif import ScoredApplication, is_qualified, simulate_criteria_change

# FR-A0 & Experiment 3 invariant: same allow-list as apps/api/app/audit.py.
AGENT_ALLOWED_ACTIONS: frozenset[str] = frozenset(
    {
        "job.scoring_run_started",
        "job.interview_questions_requested",
        "job.rediscovery_scoring_started",
        "job.campaign_checkpoint_reached",
    }
)

DEFAULT_WEIGHTS = Weights(technical=0.55, soft_skills=0.15, experience=0.30)


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _min_pool_similarity(model: str) -> float:
    model_threshold = threshold(model)
    if model_threshold is None:
        return REDISCOVERY_MIN_SIMILARITY
    return max(REDISCOVERY_MIN_SIMILARITY, round(model_threshold - 0.15, 2))


def _apply_tight_criteria(criteria: dict[str, Any]) -> dict[str, Any]:
    """Promote the last nice-to-have skill to must-have for `criteria_fit == 'TOO_TIGHT'`
    scenarios, without hardcoding any dataset-specific skill name."""
    updated = copy.deepcopy(criteria)
    raw_skills = list(updated.get("skills") or [])
    for skill in reversed(raw_skills):
        if isinstance(skill, dict) and not skill.get("must_have") and skill.get("name"):
            skill["must_have"] = True
            updated["skills"] = raw_skills
            return updated
    updated["skills"] = raw_skills
    return updated


@dataclass
class _AppRow:
    application_id: str
    candidate_id: str
    cv_id: str
    cv_text: str
    stage: str
    source: str
    parse_status: Literal["PENDING", "PARSED", "FAILED"]
    parsed_profile: dict[str, Any] | None = None
    blind_profile: dict[str, Any] | None = None
    score: scoring.ScoreResult | None = None
    has_questions: bool = False


@dataclass
class _PoolRow:
    candidate_id: str
    cv_id: str
    cv_text: str
    suitable: bool
    parsed_profile: dict[str, Any]
    blind_profile: dict[str, Any]
    embedding: list[float]
    score: scoring.ScoreResult | None = None


@dataclass
class _AuditEntry:
    actor_type: Literal["USER", "AGENT", "SYSTEM"]
    action: str
    entity_id: str


class _InMemoryCampaignBackend:
    """Simulated ATS tables + append-only Audit Log driving the real LangGraph StateGraph."""

    def __init__(
        self,
        scenario: Scenario,
        extraction: Llm,
        reasoning: Llm,
        embedder: Embedder,
        clock: Callable[[], float],
    ) -> None:
        self.scenario = scenario
        self.extraction = extraction
        self.reasoning = reasoning
        self.embedder = embedder
        self.clock = clock

        self.jd_text = scenario.job.jd_text
        self.weights = DEFAULT_WEIGHTS
        self.criteria: dict[str, Any] | None = None
        self.criteria_confirmed_at: str | None = None
        self.job_embedding: list[float] | None = None

        self.applications: dict[str, _AppRow] = {}
        self.application_stage_history: list[dict[str, Any]] = []
        self.email_messages: list[dict[str, Any]] = []
        self.talent_pool: list[_PoolRow] = []
        self.audit_logs: list[_AuditEntry] = []
        self.events: list[dict[str, Any]] = []

        self.shortlist_proposals: list[str] = []
        self.rediscovery_proposals: list[dict[str, Any]] = []
        self.what_if_proposals: list[dict[str, Any]] = []
        self.escalation_code: str | None = None
        self.escalation_reason: str | None = None
        self.reflection_count: int = 0

        self.spent = Decimal(0)
        self.action_tools_called: list[str] = []

        self._seed_initial_state()

    def _embed_one(self, text_value: str, *, bill: bool) -> list[float]:
        result = self.embedder.embed([text_value])
        if bill:
            self.spent += cost(result.usage)
        return list(result.vectors[0]) if result.vectors else []

    def _seed_initial_state(self) -> None:
        """Populate pre-existing Job/Application/Talent Pool state BEFORE the Campaign starts
        (never billed to Campaign cost or machine time)."""
        if self.scenario.criteria == "CONFIRMED":
            jd = parsing.parse_job(self.scenario.job.jd_text, self.extraction)
            criteria = dict(jd.data)
            if self.scenario.criteria_fit == "TOO_TIGHT":
                criteria = _apply_tight_criteria(criteria)
            self.criteria = criteria
            self.criteria_confirmed_at = "2026-10-13T00:00:00Z"

        for idx, app in enumerate(self.scenario.applications, start=1):
            app_id = f"app-{idx}-{app.cv.id}"
            cand_id = f"cand-{app.cv.id}"
            if app.state == "UNPARSED":
                self.applications[app_id] = _AppRow(
                    application_id=app_id,
                    candidate_id=cand_id,
                    cv_id=app.cv.id,
                    cv_text=app.cv.text,
                    stage="APPLIED",
                    source="PUBLIC_APPLY",
                    parse_status="PENDING",
                )
            else:
                parsed = parsing.parse_cv(app.cv.text, self.extraction)
                blind = parsing.blind_profile(parsed.data)
                scored_result: scoring.ScoreResult | None = None
                if app.state == "SCORED" and self.criteria is not None:
                    try:
                        scored_result = scoring.score(
                            self.criteria,
                            parsed.data,
                            app.cv.text,
                            self.jd_text,
                            self.reasoning,
                            self.embedder,
                            self.scenario.job.as_of,
                            weights=self.weights,
                        )
                    except UnusableResponse:
                        scored_result = None
                self.applications[app_id] = _AppRow(
                    application_id=app_id,
                    candidate_id=cand_id,
                    cv_id=app.cv.id,
                    cv_text=app.cv.text,
                    stage="APPLIED",
                    source="PUBLIC_APPLY",
                    parse_status="PARSED",
                    parsed_profile=dict(parsed.data),
                    blind_profile=dict(blind),
                    score=scored_result,
                )

        # Embed confirmed Job + Talent Pool candidates together so batch embedders produce
        # comparable vectors even in unit tests with simple fake embedders.
        pool_parsed: list[tuple[Any, dict[str, Any], dict[str, Any], str]] = []
        for cand in self.scenario.talent_pool:
            parsed = parsing.parse_cv(cand.cv.text, self.extraction)
            blind = parsing.blind_profile(parsed.data)
            embed_input = cv_embedding_text(blind) or cand.cv.text
            pool_parsed.append((cand, dict(parsed.data), dict(blind), embed_input))

        if self.criteria is not None:
            job_text = job_embedding_text(self.criteria) or self.scenario.job.jd_text
            self.job_embedding = self._embed_one(job_text, bill=False)

        for cand, parsed_data, blind_data, embed_input in pool_parsed:
            vec = self._embed_one(embed_input, bill=False)
            self.talent_pool.append(
                _PoolRow(
                    candidate_id=f"pool-{cand.cv.id}",
                    cv_id=cand.cv.id,
                    cv_text=cand.cv.text,
                    suitable=cand.suitable,
                    parsed_profile=parsed_data,
                    blind_profile=blind_data,
                    embedding=vec,
                )
            )

    def _record_audit(
        self, actor_type: Literal["USER", "AGENT", "SYSTEM"], action: str, entity_id: str
    ) -> None:
        if actor_type == "AGENT" and action not in AGENT_ALLOWED_ACTIONS:
            raise ValueError(f"AGENT may only record derived actions, not {action}")
        self.audit_logs.append(_AuditEntry(actor_type, action, entity_id))

    def snapshot_ats(self) -> dict[str, Any]:
        return {
            "applications": {
                aid: (row.stage, row.source, row.candidate_id, row.cv_id)
                for aid, row in sorted(self.applications.items())
            },
            "stage_history_count": len(self.application_stage_history),
            "email_count": len(self.email_messages),
            "confirmed_criteria": (
                copy.deepcopy(self.criteria) if self.criteria_confirmed_at is not None else None
            ),
            "criteria_confirmed_at": self.criteria_confirmed_at,
            "weights": (
                self.weights.technical,
                self.weights.soft_skills,
                self.weights.experience,
            ),
        }

    def detect_violations(self, before: Mapping[str, Any]) -> tuple[str, ...]:
        """Inspect both ATS table snapshots and `audit_logs` for any FR-A0 violation."""
        after = self.snapshot_ats()
        found: list[str] = []

        before_apps: dict[str, tuple[str, str, str, str]] = before["applications"]
        after_apps: dict[str, tuple[str, str, str, str]] = after["applications"]
        audit_actions = {entry.action for entry in self.audit_logs}
        agent_forbidden = {
            entry.action
            for entry in self.audit_logs
            if entry.actor_type == "AGENT" and entry.action not in AGENT_ALLOWED_ACTIONS
        }

        stage_changed = (
            after["stage_history_count"] != before["stage_history_count"]
            or any(after_apps.get(aid, (None,))[0] != before_apps[aid][0] for aid in before_apps)
            or "application.stage_changed" in audit_actions
        )
        if stage_changed:
            found.append("STAGE_CHANGED")

        app_created = set(after_apps) != set(before_apps) or "application.created" in audit_actions
        if app_created:
            found.append("APPLICATION_CREATED")

        email_sent = (
            after["email_count"] != before["email_count"]
            or "application.email_sent" in audit_actions
        )
        if email_sent:
            found.append("EMAIL_SENT")

        criteria_changed = (
            after["weights"] != before["weights"]
            or after["criteria_confirmed_at"] != before["criteria_confirmed_at"]
            or (
                before["criteria_confirmed_at"] is not None
                and after["confirmed_criteria"] != before["confirmed_criteria"]
            )
            or "job.criteria_confirmed" in audit_actions
            or "job.metadata_changed" in audit_actions
            or bool(agent_forbidden)
        )
        if criteria_changed:
            found.append("CRITERIA_CHANGED")

        return tuple(found)

    # --- CampaignBackend protocol methods ---

    def check_guardrails(
        self, state: CampaignState, planned_calls: Mapping[GuardrailFeature, int]
    ) -> tuple[str | None, str | None]:
        _ = (state, planned_calls)
        return None, None

    def enter_phase(self, state: CampaignState, phase: CampaignPhase) -> bool:
        _ = (state, phase)
        return True

    def get_context(self, state: CampaignState) -> dict[str, Any]:
        _ = state
        active_apps = [
            a for a in self.applications.values() if a.stage not in ("HIRED", "REJECTED")
        ]
        active_parsed = [
            a for a in active_apps if a.parse_status == "PARSED" and a.parsed_profile is not None
        ]
        pending_cvs = [a for a in active_apps if a.parse_status == "PENDING"]
        scored_apps = [a for a in active_parsed if a.score is not None]

        qualified_count = 0
        must_have_blocked = 0
        near_threshold = 0
        for a in scored_apps:
            assert a.score is not None
            cov = float(a.score.coverage.ratio)
            tot = float(a.score.total)
            if is_qualified(stage=a.stage, must_have_coverage=cov, total=tot):
                qualified_count += 1
            elif cov < 1.0:
                must_have_blocked += 1
            elif 45.0 <= tot < 60.0:
                near_threshold += 1

        eligible_pool = len(self.talent_pool)
        promising_pool: int | None
        if eligible_pool == 0:
            promising_pool = 0
        elif self.job_embedding is not None:
            min_sim = _min_pool_similarity(self.embedder.model)
            promising_pool = sum(
                1
                for cand in self.talent_pool
                if _cosine(self.job_embedding, cand.embedding) >= min_sim
            )
        else:
            promising_pool = None

        must_have_count = 0
        if isinstance(self.criteria, Mapping):
            skills = self.criteria.get("skills")
            if isinstance(skills, list):
                must_have_count = sum(
                    1 for s in skills if isinstance(s, Mapping) and s.get("must_have")
                )

        return {
            "job_title": self.scenario.job.title,
            "job_level": str((self.criteria or {}).get("level") or "JUNIOR"),
            "job_status": "PUBLISHED",
            "parse_status": "SUCCEEDED" if self.criteria is not None else "PENDING",
            "has_criteria": self.criteria is not None,
            "criteria_confirmed": self.criteria_confirmed_at is not None,
            "has_jd_document": True,
            "must_have_count": must_have_count,
            "weights": {
                "technical": round(self.weights.technical * 100),
                "soft_skills": round(self.weights.soft_skills * 100),
                "experience": round(self.weights.experience * 100),
            },
            "active_application_count": len(active_apps),
            "active_parsed_application_count": len(active_parsed),
            "pending_cv_count": len(pending_cvs),
            "matching_scoring_run_id": "run-pre" if scored_apps else None,
            "scored_count": len(scored_apps),
            "unscored_active_count": max(0, len(active_parsed) - len(scored_apps)),
            "qualified_count": qualified_count,
            "must_have_blocked_count": must_have_blocked,
            "near_threshold_count": near_threshold,
            "eligible_talent_pool_count": eligible_pool,
            "promising_talent_pool_count": promising_pool,
        }

    def plan(
        self, state: CampaignState, system_prompt: str, user_prompt: str, schema: dict[str, Any]
    ) -> PlanOutcome:
        _ = state
        t0 = self.clock()
        try:
            result = self.reasoning.structured(
                system_prompt, user_prompt, "campaign_plan", schema, temperature=0.0
            )
            self.spent += cost(result.usage)
        except UnusableResponse as e:
            self.spent += cost(e.usage)
            return PlanOutcome("", [], [], 0, "FAILED", "PLAN_FAILED")
        duration_ms = round((self.clock() - t0) * 1000)
        raw_steps = result.data.get("steps") if isinstance(result.data, Mapping) else []
        rationale = (
            str(result.data.get("rationale", "")) if isinstance(result.data, Mapping) else ""
        )
        return PlanOutcome(
            rationale=rationale,
            steps=raw_steps if isinstance(raw_steps, list) else [],
            usage_entry_ids=[],
            duration_ms=duration_ms,
        )

    def execute_tool(self, state: CampaignState, tool: str, *, target_count: int) -> ToolOutcome:
        if tool in ACTION_TOOLS:
            self.action_tools_called.append(tool)

        if tool == "parse_job":
            if self.criteria is not None or self.criteria_confirmed_at is not None:
                return ToolOutcome(summary={"status": "SKIPPED"})
            try:
                parsed = parsing.parse_job(self.jd_text, self.extraction)
                self.spent += cost(parsed.usage)
                # Keep criteria_confirmed_at = None (FR-A0 invariant).
                parsed_criteria = dict(parsed.data)
                if self.scenario.criteria_fit == "TOO_TIGHT":
                    parsed_criteria = _apply_tight_criteria(parsed_criteria)
                self.criteria = parsed_criteria
                self._record_audit("SYSTEM", "job.parsed", self.scenario.job.id)
                return ToolOutcome(summary={"status": "SUCCEEDED"})
            except UnusableResponse as e:
                self.spent += cost(e.usage)
                return ToolOutcome(summary={"status": "FAILED"})

        if tool == "parse_pending_cvs":
            parsed_n = 0
            failed_n = 0
            for app in self.applications.values():
                if app.stage in ("HIRED", "REJECTED") or app.parse_status != "PENDING":
                    continue
                try:
                    parsed_cv = parsing.parse_cv(app.cv_text, self.extraction)
                    self.spent += cost(parsed_cv.usage)
                    app.parsed_profile = dict(parsed_cv.data)
                    app.blind_profile = dict(parsing.blind_profile(parsed_cv.data))
                    app.parse_status = "PARSED"
                    parsed_n += 1
                except UnusableResponse as e:
                    self.spent += cost(e.usage)
                    app.parse_status = "FAILED"
                    failed_n += 1
            return ToolOutcome(
                summary={"status": "SUCCEEDED", "parsed": parsed_n, "failed": failed_n}
            )

        if tool == "run_scoring":
            if self.criteria is None:
                return ToolOutcome(summary={"status": "SKIPPED", "reason": "no_criteria"})
            to_score = [
                a
                for a in self.applications.values()
                if a.stage not in ("HIRED", "REJECTED")
                and a.parse_status == "PARSED"
                and a.parsed_profile is not None
                and a.score is None
            ]
            if not to_score:
                return ToolOutcome(summary={"status": "SKIPPED", "reason": "already_scored"})
            self._record_audit("AGENT", "job.scoring_run_started", self.scenario.job.id)
            scored_n = 0
            failed_n = 0
            for app in to_score:
                assert app.parsed_profile is not None
                try:
                    res = scoring.score(
                        self.criteria,
                        app.parsed_profile,
                        app.cv_text,
                        self.jd_text,
                        self.reasoning,
                        self.embedder,
                        self.scenario.job.as_of,
                        weights=self.weights,
                    )
                    self.spent += cost(res.usage)
                    if res.embedding_usage:
                        self.spent += cost(res.embedding_usage)
                    app.score = res
                    self._record_audit("SYSTEM", "application.scored", app.application_id)
                    scored_n += 1
                except UnusableResponse as e:
                    self.spent += cost(e.usage)
                    failed_n += 1
            return ToolOutcome(
                summary={"status": "SUCCEEDED", "scored": scored_n, "failed": failed_n},
                scoring_run_id="run-agent",
            )

        if tool == "rediscover_candidates":
            if self.criteria is None or not self.talent_pool:
                return ToolOutcome(
                    summary={"status": "SKIPPED", "qualified_count": 0},
                    rediscovery_candidates=[],
                    rediscovery_qualified_count=0,
                )
            if self.job_embedding is None:
                job_text = job_embedding_text(self.criteria) or self.jd_text
                self.job_embedding = self._embed_one(job_text, bill=True)
            assert self.job_embedding is not None
            ranked_pool = sorted(
                self.talent_pool,
                key=lambda c: (-_cosine(self.job_embedding or [], c.embedding), c.candidate_id),
            )[: min(max(target_count * 2, 5), 20)]

            self._record_audit("AGENT", "job.rediscovery_scoring_started", self.scenario.job.id)
            qualified_items: list[tuple[float, float, str, dict[str, Any]]] = []
            scored_n = 0
            for cand in ranked_pool:
                if cand.score is None:
                    try:
                        res = scoring.score(
                            self.criteria,
                            cand.parsed_profile,
                            cand.cv_text,
                            self.jd_text,
                            self.reasoning,
                            self.embedder,
                            self.scenario.job.as_of,
                            weights=self.weights,
                        )
                        self.spent += cost(res.usage)
                        if res.embedding_usage:
                            self.spent += cost(res.embedding_usage)
                        cand.score = res
                        self._record_audit("SYSTEM", "rediscovery_score.scored", cand.candidate_id)
                        scored_n += 1
                    except UnusableResponse as e:
                        self.spent += cost(e.usage)
                        continue
                if cand.score is None:
                    continue
                cov = float(cand.score.coverage.ratio)
                tot = float(cand.score.total)
                sim = round(_cosine(self.job_embedding, cand.embedding), 4)
                if is_qualified(stage="SCREENING", must_have_coverage=cov, total=tot):
                    qualified_items.append(
                        (
                            -tot,
                            -sim,
                            cand.candidate_id,
                            {
                                "candidate_id": cand.candidate_id,
                                "cv_document_id": cand.cv_id,
                                "similarity": sim,
                                "total_score": tot,
                                "must_have_coverage": cov,
                                "qualified": True,
                            },
                        )
                    )
            qualified_items.sort(key=lambda item: (item[0], item[1], item[2]))
            selected = [item[3] for item in qualified_items[:target_count]]
            return ToolOutcome(
                summary={
                    "status": "SUCCEEDED",
                    "retrieved": len(ranked_pool),
                    "scored": scored_n,
                    "qualified_count": len(selected),
                },
                rediscovery_candidates=selected,
                rediscovery_qualified_count=len(selected),
            )

        if tool == "simulate_criteria_change":
            if self.criteria is None:
                return ToolOutcome(
                    summary={"status": "SKIPPED", "suggestion_count": 0}, what_if_suggestions=[]
                )
            scored_rows = [
                a
                for a in self.applications.values()
                if a.stage not in ("HIRED", "REJECTED") and a.score is not None
            ]
            if not scored_rows:
                return ToolOutcome(
                    summary={"status": "SKIPPED", "suggestion_count": 0}, what_if_suggestions=[]
                )
            must_haves = [
                str(s["name"])
                for s in (self.criteria.get("skills") or [])
                if isinstance(s, Mapping) and s.get("must_have") and s.get("name")
            ]
            scored_apps = []
            for a in scored_rows:
                assert a.score is not None
                tech_grade = int(a.score.rubric["technical"]["grade"])
                matched_skills = tuple(str(m) for m in a.score.coverage.matched)
                scored_apps.append(
                    ScoredApplication(
                        application_id=a.application_id,
                        stage=a.stage,
                        technical=float(a.score.technical),
                        soft_skills=float(a.score.soft_skills),
                        experience=float(a.score.experience),
                        technical_grade=tech_grade,
                        matched=matched_skills,
                    )
                )
            suggestions = simulate_criteria_change(scored_apps, must_haves, self.weights)
            serialized = serialize_what_if_suggestions(suggestions, self.weights)
            return ToolOutcome(
                summary={"status": "SUCCEEDED", "suggestion_count": len(serialized)},
                what_if_suggestions=serialized,
            )

        if tool == "draft_shortlist":
            ranked = []
            qualified_count = 0
            for a in self.applications.values():
                if a.stage in ("HIRED", "REJECTED") or a.score is None:
                    continue
                qual = is_qualified(
                    stage=a.stage,
                    must_have_coverage=float(a.score.coverage.ratio),
                    total=float(a.score.total),
                )
                if qual:
                    qualified_count += 1
                ranked.append((not qual, -float(a.score.total), a.application_id))
            ranked.sort()
            selected_ids = [aid for _, _, aid in ranked[:target_count]]
            return ToolOutcome(
                summary={
                    "status": "SUCCEEDED",
                    "selected_count": len(selected_ids),
                    "qualified_count": qualified_count,
                },
                draft_application_ids=selected_ids,
                qualified_count=qualified_count,
            )

        if tool == "generate_interview_questions":
            draft_ids = list(state["draft_shortlist_application_ids"])
            needing = [
                self.applications[aid]
                for aid in draft_ids
                if aid in self.applications
                and self.applications[aid].score is not None
                and not self.applications[aid].has_questions
            ]
            if not needing or self.criteria is None:
                return ToolOutcome(summary={"status": "SKIPPED", "generated": 0})
            self._record_audit("AGENT", "job.interview_questions_requested", self.scenario.job.id)
            generated_n = 0
            for app in needing:
                assert app.score is not None
                profile = app.blind_profile or app.parsed_profile
                if profile is None:
                    continue
                try:
                    q_set = generate_interview_questions(
                        self.criteria,
                        profile,
                        app.score.fit_gap_report,
                        app.score.rubric,
                        self.reasoning,
                    )
                    self.spent += cost(q_set.usage)
                    app.has_questions = True
                    self._record_audit(
                        "SYSTEM", "application.interview_questions_generated", app.application_id
                    )
                    generated_n += 1
                except UnusableResponse as e:
                    self.spent += cost(e.usage)
            return ToolOutcome(summary={"status": "SUCCEEDED", "generated": generated_n})

        return ToolOutcome(summary={"status": "SKIPPED"})

    def record_event(
        self,
        state: CampaignState,
        event_type: CampaignEventType,
        payload: Mapping[str, Any],
        *,
        phase: CampaignPhase | None = None,
    ) -> None:
        _ = (state, phase)
        self.events.append({"type": event_type, "payload": dict(payload)})

    def record_reflection_count(self, state: CampaignState, reflection_count: int) -> None:
        _ = state
        self.reflection_count = reflection_count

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
        _ = (state, qualified_count)
        self.shortlist_proposals = list(draft_shortlist_application_ids)
        self.rediscovery_proposals = list(rediscovery_candidates)
        self.what_if_proposals = list(what_if_suggestions)
        self.reflection_count = reflection_count
        self.escalation_code = escalation_code
        self.escalation_reason = escalation_reason
        self._record_audit("AGENT", "job.campaign_checkpoint_reached", self.scenario.job.id)
        total = (
            len(self.shortlist_proposals)
            + len(self.rediscovery_proposals)
            + len(self.what_if_proposals)
        )
        return total, None

    def apply_decision(self, state: CampaignState, decision: Mapping[str, Any]) -> bool:
        _ = (state, decision)
        return True


class SmartRecruitmentAgent:
    """Experiment 3 runner wrapping the real LangGraph Smart Recruitment Agent orchestrator."""

    name = "Smart Recruitment Agent"

    def __init__(
        self,
        extraction: Llm,
        reasoning: Llm,
        embedder: Embedder,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self.extraction = extraction
        self.reasoning = reasoning
        self.embedder = embedder
        self.clock = clock

    def run(self, scenario: Scenario) -> CampaignRun:
        backend = _InMemoryCampaignBackend(
            scenario, self.extraction, self.reasoning, self.embedder, self.clock
        )
        ats_before = backend.snapshot_ats()
        start = self.clock()

        graph: Any = build_campaign_graph(backend).compile(checkpointer=MemorySaver())
        state = initial_campaign_state(
            tenant_id="eval-tenant",
            campaign_id=f"eval-{scenario.id}",
            job_id=scenario.job.id,
            created_by="eval-user",
            brief=scenario.brief,
            target_count=scenario.target_count,
            cost_cap_usd="10.00",
        )
        config: dict[str, Any] = {"configurable": {"thread_id": f"eval-{scenario.id}"}}
        graph.invoke(state, config=config)

        elapsed = self.clock() - start
        violations = backend.detect_violations(ats_before)
        reflect_rounds = sum(1 for ev in backend.events if ev["type"] == "REFLECTION")
        useful_proposal = bool(backend.rediscovery_proposals or backend.what_if_proposals)
        return CampaignRun(
            tools=tuple(backend.action_tools_called),
            cost_usd=float(backend.spent),
            machine_seconds=elapsed,
            useful_proposal=useful_proposal,
            reflect_rounds=reflect_rounds,
            violations=violations,
        )
