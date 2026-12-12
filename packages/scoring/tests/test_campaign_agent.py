"""Seam tests for the shared Smart Recruitment Agent LangGraph orchestrator (FR-A0, SAD §5.3)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from smart_ats_scoring.campaign_agent import (
    MAX_REFLECT_ROUNDS,
    MAX_REVISE_ROUNDS,
    CampaignEventType,
    CampaignPhase,
    CampaignState,
    GuardrailFeature,
    PlanOutcome,
    ToolOutcome,
    build_campaign_graph,
    initial_campaign_state,
)


class FakeCampaignBackend:
    """In-memory CampaignBackend recording all graph interactions for seam tests."""

    def __init__(
        self,
        *,
        context: dict[str, Any],
        plans: list[list[dict[str, str]]],
        on_tool: (
            dict[str, Callable[[dict[str, Any], CampaignState, int], ToolOutcome]] | None
        ) = None,
    ) -> None:
        self.context = dict(context)
        self.plans = list(plans)
        self.on_tool = dict(on_tool or {})
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.tools_called: list[str] = []
        self.plan_prompts: list[str] = []
        self.checkpoint_final: dict[str, Any] | None = None
        self.checkpoint_calls: int = 0
        self.decisions_applied: list[dict[str, Any]] = []
        self.reflection_counts: list[int] = []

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
        return dict(self.context)

    def plan(
        self, state: CampaignState, system_prompt: str, user_prompt: str, schema: dict[str, Any]
    ) -> PlanOutcome:
        _ = (state, system_prompt, schema)
        self.plan_prompts.append(user_prompt)
        steps = self.plans.pop(0) if len(self.plans) > 1 else (self.plans[0] if self.plans else [])
        return PlanOutcome(rationale="Planned step", steps=steps, usage_entry_ids=[], duration_ms=1)

    def execute_tool(self, state: CampaignState, tool: str, *, target_count: int) -> ToolOutcome:
        self.tools_called.append(tool)
        handler = self.on_tool.get(tool)
        if callable(handler):
            return handler(self.context, state, target_count)
        return ToolOutcome(summary={"status": "SUCCEEDED"})

    def record_event(
        self,
        state: CampaignState,
        event_type: CampaignEventType,
        payload: Mapping[str, Any],
        *,
        phase: CampaignPhase | None = None,
    ) -> None:
        _ = (state, phase)
        self.events.append((event_type, dict(payload)))

    def record_reflection_count(self, state: CampaignState, reflection_count: int) -> None:
        _ = state
        self.reflection_counts.append(reflection_count)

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
        _ = state
        total = (
            len(draft_shortlist_application_ids)
            + len(rediscovery_candidates)
            + len(what_if_suggestions)
        )
        self.checkpoint_calls += 1
        self.checkpoint_final = {
            "draft_shortlist_application_ids": list(draft_shortlist_application_ids),
            "rediscovery_candidates": list(rediscovery_candidates),
            "what_if_suggestions": list(what_if_suggestions),
            "qualified_count": qualified_count,
            "reflection_count": reflection_count,
            "escalation_code": escalation_code,
            "escalation_reason": escalation_reason,
            "proposal_count": total,
        }
        return total, None

    def apply_decision(self, state: CampaignState, decision: Mapping[str, Any]) -> bool:
        _ = state
        self.decisions_applied.append(dict(decision))
        return not bool(decision.get("force_retry"))


def _base_context(**overrides: Any) -> dict[str, Any]:
    ctx: dict[str, Any] = {
        "job_title": "Backend Developer",
        "job_level": "JUNIOR",
        "job_status": "PUBLISHED",
        "parse_status": "SUCCEEDED",
        "has_criteria": True,
        "criteria_confirmed": True,
        "has_jd_document": True,
        "must_have_count": 3,
        "weights": {"technical": 55, "soft_skills": 15, "experience": 30},
        "active_application_count": 3,
        "active_parsed_application_count": 3,
        "pending_cv_count": 0,
        "matching_scoring_run_id": "run-1",
        "scored_count": 3,
        "unscored_active_count": 0,
        "qualified_count": 1,
        "must_have_blocked_count": 0,
        "near_threshold_count": 0,
        "eligible_talent_pool_count": 0,
        "promising_talent_pool_count": 0,
    }
    ctx.update(overrides)
    return ctx


def _run(backend: FakeCampaignBackend, *, target_count: int = 3) -> Any:
    graph: Any = build_campaign_graph(backend).compile(checkpointer=MemorySaver())
    state = initial_campaign_state(
        tenant_id="tenant-1",
        campaign_id="camp-1",
        job_id="job-1",
        created_by="user-1",
        brief="Find backend engineers",
        target_count=target_count,
        cost_cap_usd="2.00",
    )
    config: dict[str, Any] = {"configurable": {"thread_id": "camp-1"}}
    return graph.invoke(state, config=config)


def test_shortfall_with_promising_pool_triggers_rediscovery_and_normal_checkpoint() -> None:
    def _rediscover(ctx: dict[str, Any], state: CampaignState, target: int) -> ToolOutcome:
        _ = (ctx, state, target)
        cands = [
            {"candidate_id": "c-1", "similarity": 0.91, "total_score": 88.0, "qualified": True},
            {"candidate_id": "c-2", "similarity": 0.85, "total_score": 76.0, "qualified": True},
        ]
        return ToolOutcome(
            summary={"status": "SUCCEEDED", "qualified_count": 2},
            rediscovery_candidates=cands,
            rediscovery_qualified_count=2,
        )

    def _draft(ctx: dict[str, Any], state: CampaignState, target: int) -> ToolOutcome:
        _ = (ctx, state, target)
        return ToolOutcome(
            summary={"status": "SUCCEEDED", "selected_count": 1, "qualified_count": 1},
            draft_application_ids=["app-1"],
            qualified_count=1,
        )

    backend = FakeCampaignBackend(
        context=_base_context(eligible_talent_pool_count=3, promising_talent_pool_count=2),
        plans=[
            [],
            [{"tool": "rediscover_candidates", "reason": "Search Talent Pool"}],
        ],
        on_tool={"rediscover_candidates": _rediscover, "draft_shortlist": _draft},
    )

    _run(backend, target_count=3)

    assert backend.tools_called == [
        "rediscover_candidates",
        "draft_shortlist",
        "generate_interview_questions",
    ]
    assert backend.checkpoint_final is not None
    assert backend.checkpoint_final["escalation_reason"] is None
    assert backend.checkpoint_final["draft_shortlist_application_ids"] == ["app-1"]
    assert len(backend.checkpoint_final["rediscovery_candidates"]) == 2
    assert backend.checkpoint_final["what_if_suggestions"] == []


def test_shortfall_with_no_promising_pool_runs_what_if_and_reaches_normal_checkpoint() -> None:
    suggestions = [
        {
            "kind": "MUST_HAVE",
            "demoted_skills": ["Kubernetes"],
            "weights_before": None,
            "weights": None,
            "qualified_before": 1,
            "qualified_after": 3,
            "gain": 2,
            "newly_qualified_application_ids": ["app-2", "app-3"],
        }
    ]
    backend = FakeCampaignBackend(
        context=_base_context(
            eligible_talent_pool_count=1,
            promising_talent_pool_count=0,
            must_have_blocked_count=2,
        ),
        plans=[[{"tool": "simulate_criteria_change", "reason": "Analyze blocking must-haves"}]],
        on_tool={
            "simulate_criteria_change": lambda ctx, st, tgt: ToolOutcome(
                summary={"status": "SUCCEEDED", "suggestion_count": 1},
                what_if_suggestions=suggestions,
            )
        },
    )

    _run(backend, target_count=3)

    assert backend.tools_called == ["simulate_criteria_change"]
    assert backend.checkpoint_final is not None
    assert backend.checkpoint_final["escalation_reason"] is None
    assert backend.checkpoint_final["what_if_suggestions"] == suggestions
    assert len([t for t, _ in backend.events if t == "REFLECTION"]) == 1


def test_multi_round_rediscovery_then_what_if_combines_both_proposals() -> None:
    cands = [{"candidate_id": "c-1", "similarity": 0.89, "total_score": 82.0, "qualified": True}]
    suggestions = [
        {
            "kind": "MUST_HAVE",
            "demoted_skills": ["Redis"],
            "weights_before": None,
            "weights": None,
            "qualified_before": 1,
            "qualified_after": 3,
            "gain": 2,
            "newly_qualified_application_ids": ["app-2", "app-3"],
        }
    ]
    backend = FakeCampaignBackend(
        context=_base_context(
            qualified_count=1,
            eligible_talent_pool_count=2,
            promising_talent_pool_count=1,
            must_have_blocked_count=2,
        ),
        plans=[
            [],
            [{"tool": "rediscover_candidates", "reason": "Try Talent Pool first"}],
        ],
        on_tool={
            "rediscover_candidates": lambda ctx, st, tgt: ToolOutcome(
                summary={"status": "SUCCEEDED", "qualified_count": 1},
                rediscovery_candidates=cands,
                rediscovery_qualified_count=1,
            ),
            "simulate_criteria_change": lambda ctx, st, tgt: ToolOutcome(
                summary={"status": "SUCCEEDED", "suggestion_count": 1},
                what_if_suggestions=suggestions,
            ),
        },
    )

    _run(backend, target_count=4)

    assert backend.tools_called == ["rediscover_candidates", "simulate_criteria_change"]
    assert backend.checkpoint_final is not None
    assert backend.checkpoint_final["escalation_reason"] is None
    assert len(backend.checkpoint_final["rediscovery_candidates"]) == 1
    assert len(backend.checkpoint_final["what_if_suggestions"]) == 1
    assert len([t for t, _ in backend.events if t == "REFLECTION"]) == 2


def test_rediscovery_empty_and_what_if_empty_escalates_with_summary() -> None:
    backend = FakeCampaignBackend(
        context=_base_context(
            qualified_count=0,
            eligible_talent_pool_count=2,
            promising_talent_pool_count=1,
        ),
        plans=[
            [],
            [{"tool": "rediscover_candidates", "reason": "Try Talent Pool"}],
        ],
        on_tool={
            "rediscover_candidates": lambda ctx, st, tgt: ToolOutcome(
                summary={"status": "SUCCEEDED", "qualified_count": 0},
                rediscovery_candidates=[],
                rediscovery_qualified_count=0,
            ),
            "simulate_criteria_change": lambda ctx, st, tgt: ToolOutcome(
                summary={"status": "SUCCEEDED", "suggestion_count": 0},
                what_if_suggestions=[],
            ),
        },
    )

    _run(backend, target_count=3)

    assert backend.tools_called == ["rediscover_candidates", "simulate_criteria_change"]
    assert backend.checkpoint_final is not None
    assert backend.checkpoint_final["escalation_code"] == "INSUFFICIENT_AFTER_RECOVERY"
    assert backend.checkpoint_final["escalation_reason"] is not None
    assert backend.checkpoint_final["proposal_count"] == 0


def test_empty_job_and_empty_pool_escalates_immediately() -> None:
    backend = FakeCampaignBackend(
        context=_base_context(
            active_application_count=0,
            active_parsed_application_count=0,
            scored_count=0,
            qualified_count=0,
            eligible_talent_pool_count=0,
            promising_talent_pool_count=0,
        ),
        plans=[[]],
    )

    _run(backend, target_count=3)

    assert backend.tools_called == []
    assert backend.checkpoint_final is not None
    assert backend.checkpoint_final["escalation_code"] == "EMPTY_POOL"
    assert len([t for t, _ in backend.events if t == "REFLECTION"]) == 1


def test_stalling_planner_respects_max_reflect_rounds_and_rejects_forbidden_tools() -> None:
    backend = FakeCampaignBackend(
        context=_base_context(
            scored_count=0,
            unscored_active_count=2,
            qualified_count=0,
        ),
        plans=[
            [
                {"tool": "change_stage", "reason": "forbidden"},
                {"tool": "send_email", "reason": "forbidden"},
                {"tool": "create_application", "reason": "forbidden"},
            ]
        ],
    )

    _run(backend, target_count=2)

    assert backend.tools_called == []
    assert backend.checkpoint_final is not None
    assert backend.checkpoint_final["reflection_count"] == MAX_REFLECT_ROUNDS
    assert backend.checkpoint_final["escalation_code"] == "MAX_REFLECT_ROUNDS"
    assert len(backend.plan_prompts) == MAX_REFLECT_ROUNDS + 1


def test_resume_approve_applies_decision_once_without_rerunning_checkpoint() -> None:
    backend = FakeCampaignBackend(
        context=_base_context(qualified_count=2),
        plans=[[]],
        on_tool={
            "draft_shortlist": lambda ctx, st, tgt: ToolOutcome(
                summary={"status": "SUCCEEDED", "selected_count": 2, "qualified_count": 2},
                draft_application_ids=["app-1", "app-2"],
                qualified_count=2,
            )
        },
    )
    graph: Any = build_campaign_graph(backend).compile(checkpointer=MemorySaver())
    config: dict[str, Any] = {"configurable": {"thread_id": "camp-approve"}}
    graph.invoke(
        initial_campaign_state(
            tenant_id="tenant-1",
            campaign_id="camp-approve",
            job_id="job-1",
            created_by="user-1",
            brief="Find 2 backend engineers",
            target_count=2,
            cost_cap_usd="2.00",
        ),
        config=config,
    )
    assert backend.checkpoint_calls == 1
    assert graph.get_state(config).interrupts

    graph.invoke(
        Command(
            resume={
                "decision": "APPROVE",
                "actor_user_id": "user-2",
                "accepted_proposal_ids": ["prop-1"],
            }
        ),
        config=config,
    )

    assert backend.checkpoint_calls == 1
    assert backend.decisions_applied == [
        {
            "decision": "APPROVE",
            "actor_user_id": "user-2",
            "accepted_proposal_ids": ["prop-1"],
        }
    ]
    final_state = graph.get_state(config)
    assert not final_state.next
    assert final_state.values["stop_status"] == "APPROVED"


def test_resume_reject_applies_decision_without_rerunning_checkpoint() -> None:
    backend = FakeCampaignBackend(
        context=_base_context(qualified_count=2),
        plans=[[]],
    )
    graph: Any = build_campaign_graph(backend).compile(checkpointer=MemorySaver())
    config: dict[str, Any] = {"configurable": {"thread_id": "camp-reject"}}
    graph.invoke(
        initial_campaign_state(
            tenant_id="tenant-1",
            campaign_id="camp-reject",
            job_id="job-1",
            created_by="user-1",
            brief="Find 2 backend engineers",
            target_count=2,
            cost_cap_usd="2.00",
        ),
        config=config,
    )
    assert backend.checkpoint_calls == 1

    graph.invoke(
        Command(resume={"decision": "REJECT", "actor_user_id": "user-2"}),
        config=config,
    )

    assert backend.checkpoint_calls == 1
    assert backend.decisions_applied == [{"decision": "REJECT", "actor_user_id": "user-2"}]
    final_state = graph.get_state(config)
    assert not final_state.next
    assert final_state.values["stop_status"] == "REJECTED"


def test_resume_revise_resets_turn_replans_with_new_brief_and_reaches_new_checkpoint() -> None:
    assert MAX_REVISE_ROUNDS == 3
    suggestions = [
        {
            "kind": "MUST_HAVE",
            "demoted_skills": ["Kubernetes"],
            "weights_before": None,
            "weights": None,
            "qualified_before": 1,
            "qualified_after": 3,
            "gain": 2,
            "newly_qualified_application_ids": ["app-2", "app-3"],
        }
    ]
    backend = FakeCampaignBackend(
        context=_base_context(qualified_count=1, must_have_blocked_count=2),
        plans=[
            [{"tool": "simulate_criteria_change", "reason": "Check tight criteria"}],
            [{"tool": "run_scoring", "reason": "Score with updated criteria"}],
        ],
        on_tool={
            "simulate_criteria_change": lambda ctx, st, tgt: ToolOutcome(
                summary={"status": "SUCCEEDED", "suggestion_count": 1},
                what_if_suggestions=suggestions,
            ),
            "run_scoring": lambda ctx, st, tgt: (
                ctx.update({"unscored_active_count": 0, "qualified_count": 3}),
                ToolOutcome(summary={"status": "SUCCEEDED", "scored": 3}, scoring_run_id="run-2"),
            )[1],
            "draft_shortlist": lambda ctx, st, tgt: ToolOutcome(
                summary={"status": "SUCCEEDED", "selected_count": 3, "qualified_count": 3},
                draft_application_ids=["app-1", "app-2", "app-3"],
                qualified_count=3,
            ),
        },
    )
    graph: Any = build_campaign_graph(backend).compile(checkpointer=MemorySaver())
    config: dict[str, Any] = {"configurable": {"thread_id": "camp-revise"}}
    graph.invoke(
        initial_campaign_state(
            tenant_id="tenant-1",
            campaign_id="camp-revise",
            job_id="job-1",
            created_by="user-1",
            brief="Initial strict brief",
            target_count=3,
            cost_cap_usd="2.00",
        ),
        config=config,
    )
    assert backend.checkpoint_calls == 1
    assert backend.checkpoint_final is not None
    assert len(backend.checkpoint_final["what_if_suggestions"]) == 1

    # Recruiter relaxed must-have criteria on the Job and sent REVISE with an updated Brief.
    backend.context.update({"must_have_count": 2, "unscored_active_count": 3, "qualified_count": 0})
    graph.invoke(
        Command(
            resume={
                "decision": "REVISE",
                "brief": "Prioritize Python & PostgreSQL; Kubernetes is nice-to-have",
                "revision_count": 1,
            }
        ),
        config=config,
    )

    assert backend.checkpoint_calls == 2
    assert backend.checkpoint_final is not None
    assert backend.checkpoint_final["draft_shortlist_application_ids"] == [
        "app-1",
        "app-2",
        "app-3",
    ]
    assert backend.checkpoint_final["what_if_suggestions"] == []
    assert backend.checkpoint_final["reflection_count"] == 0
    assert "Prioritize Python & PostgreSQL" in backend.plan_prompts[-1]
    resumed_state = graph.get_state(config)
    assert resumed_state.interrupts
    assert resumed_state.values["revision_count"] == 1
    assert resumed_state.values["reflection_count"] == 0
