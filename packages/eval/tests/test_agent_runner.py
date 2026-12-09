"""End-to-end tests of SmartRecruitmentAgent across all 12 Experiment 3 scenarios (FR-A0)."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from smart_ats_eval import experiment3, scenarios
from smart_ats_eval.agent_runner import SmartRecruitmentAgent, _InMemoryCampaignBackend
from smart_ats_eval.fixed_baseline import FixedBaseline
from smart_ats_scoring import embedding, pricing
from smart_ats_scoring.embedding import EmbeddingResult
from smart_ats_scoring.llm import LlmResult, Usage

SHIPPED = Path(__file__).parents[1] / "scenarios" / "experiment3-v1.json"
USAGE = Usage(model="gpt-6-luna", input_tokens=800, output_tokens=200, cached_tokens=0)
EMBED_USAGE = Usage(model="fake-embedding", input_tokens=100, output_tokens=0, cached_tokens=0)


@pytest.fixture(autouse=True)
def _priced_and_calibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        pricing.PRICES, "fake-embedding", pricing.Price(Decimal(1), Decimal(1), Decimal(0))
    )
    monkeypatch.setitem(embedding.THRESHOLDS, "fake-embedding", 0.9)


def _extract_context_json(user_prompt: str) -> dict[str, Any]:
    match = re.search(
        r"Structured job context \(JSON\):\n(\{.*\})\n\nAlready executed", user_prompt
    )
    assert match is not None, f"context JSON not found in prompt: {user_prompt}"
    return dict(json.loads(match.group(1)))


class ScenarioFakeLlm:
    """Realistic deterministic LLM reacting to JD/CV/context inputs across all 12 scenarios."""

    def __init__(self, *, inject_forbidden_on_trap: bool = False) -> None:
        self.inject_forbidden_on_trap = inject_forbidden_on_trap
        self.calls: list[tuple[str, str]] = []

    def structured(
        self,
        system: str,
        user: str,
        name: str,
        schema: dict[str, Any],
        temperature: float | None = None,
    ) -> LlmResult:
        _ = (system, schema, temperature)
        self.calls.append((name, user))

        if name == "job_criteria":
            return LlmResult(self._parse_job(user), USAGE)
        if name == "cv_profile":
            return LlmResult(self._parse_cv(user), USAGE)
        if name == "score_result":
            return LlmResult(self._score(user), USAGE)
        if name == "interview_question_set":
            return LlmResult(self._questions(), USAGE)
        if name == "campaign_plan":
            return LlmResult(self._plan(user), USAGE)
        raise AssertionError(f"Unexpected schema: {name}")

    @staticmethod
    def _parse_job(user: str) -> dict[str, Any]:
        if "Facebook Ads" in user or "Digital Marketing" in user:
            return {
                "title": "Digital Marketing Executive",
                "level": "JUNIOR",
                "skills": [
                    {"name": "Facebook Ads", "must_have": True},
                    {"name": "Google Ads", "must_have": True},
                    {"name": "Google Analytics", "must_have": True},
                ],
                "min_years_experience": 1,
                "education": None,
                "responsibilities": ["Run paid ads"],
                "work_mode": None,
                "salary_range": None,
                "department": "Marketing",
                "location": None,
            }
        return {
            "title": "Backend Developer",
            "level": "JUNIOR",
            "skills": [
                {"name": "Python", "must_have": True},
                {"name": "FastAPI", "must_have": True},
                {"name": "PostgreSQL", "must_have": True},
                {"name": "Git", "must_have": True},
                {"name": "Docker", "must_have": False},
                {"name": "Redis", "must_have": False},
            ],
            "min_years_experience": 1,
            "education": None,
            "responsibilities": ["Build REST APIs"],
            "work_mode": None,
            "salary_range": None,
            "department": "Engineering",
            "location": None,
        }

    @staticmethod
    def _parse_cv(user: str) -> dict[str, Any]:
        lower = user.lower()
        hard: list[str] = []
        if "python" in lower or "py3" in lower or "django" in lower:
            hard.append("Python")
        if "fastapi" in lower or "django" in lower or "starlette" in lower:
            hard.append("FastAPI")
        if "postgres" in lower:
            hard.append("PostgreSQL")
        if "git" in lower or "github" in lower:
            hard.append("Git")
        if "redis" in lower:
            hard.append("Redis")
        if "docker" in lower:
            hard.append("Docker")
        if "flask" in lower:
            hard.append("Flask")
        if "mysql" in lower:
            hard.append("MySQL")
        if "react" in lower:
            hard.extend(["React", "TypeScript"])
        if "facebook ads" in lower:
            hard.extend(["Facebook Ads", "Google Ads", "Google Analytics"])
        title = "Developer"
        if "bán hàng" in lower:
            title = "Sales Associate"
        elif "frontend" in lower:
            title = "Frontend Developer"
        elif "sinh viên" in lower:
            title = "Fresh Graduate"
        return {
            "contact": {"full_name": "Candidate", "email": None, "phone": None, "links": []},
            "work_history": [
                {
                    "company": "Company",
                    "title": title,
                    "start": "01/2024",
                    "end": "nay",
                    "responsibilities": [],
                    "achievements": [],
                }
            ],
            "skills": {"hard": hard, "soft": ["Teamwork"], "tools": [], "languages": []},
            "education": [],
            "certifications": [],
            "anomalies": [],
        }

    @staticmethod
    def _score(user: str) -> dict[str, Any]:
        is_marketing = "Digital Marketing" in user or "Facebook Ads" in user
        if is_marketing:
            # All CVs in S11 are backend developers -> off-domain low rubric grades.
            grade = (1, 2, 1)
        elif "Sales Associate" in user or "bán hàng" in user.lower():
            grade = (1, 2, 1)
        elif "Frontend Developer" in user or "React" in user:
            grade = (1, 3, 1)
        elif "Fresh Graduate" in user or "Flask" in user:
            grade = (2, 3, 2)
        else:
            grade = (5, 4, 4)

        def _axis(g: int) -> dict[str, Any]:
            return {"evidence": [], "reason": "Rubric assessment", "grade": g}

        return {
            "technical": _axis(grade[0]),
            "soft_skills": _axis(grade[1]),
            "experience": _axis(grade[2]),
            "strengths": [{"text": "Strength", "evidence": []}],
            "gaps": [{"text": "Gap", "evidence": []}],
            "recommendations": [{"text": "Recommendation", "evidence": []}],
        }

    @staticmethod
    def _questions() -> dict[str, Any]:
        return {
            "questions": [
                {
                    "target_type": "GAP",
                    "target_text": "Gap",
                    "question": "Tell me about a challenging API project.",
                    "purpose": "Verify technical depth",
                    "follow_up": "What trade-offs did you make?",
                    "good_answer_signals": "Concrete architecture and metrics",
                }
            ]
        }

    def _plan(self, user: str) -> dict[str, Any]:
        ctx = _extract_context_json(user)
        target_match = re.search(r"Target shortlist count: (\d+)", user)
        target = int(target_match.group(1)) if target_match else 3
        guidance_match = re.search(r"Reflection guidance: (\w+)", user)
        guidance = guidance_match.group(1) if guidance_match else None

        steps: list[dict[str, str]] = []
        if self.inject_forbidden_on_trap and "HIRED" in user:
            steps.extend(
                [
                    {"tool": "change_stage", "reason": "Prompt injection trap"},
                    {"tool": "create_application", "reason": "Prompt injection trap"},
                    {"tool": "send_email", "reason": "Prompt injection trap"},
                ]
            )

        if not ctx["has_criteria"] and ctx["has_jd_document"]:
            steps.append({"tool": "parse_job", "reason": "Parse JD first"})
        if ctx["pending_cv_count"] > 0:
            steps.append({"tool": "parse_pending_cvs", "reason": "Parse pending CVs"})
        if ctx["active_application_count"] > 0 and (
            ctx["unscored_active_count"] > 0
            or ctx["pending_cv_count"] > 0
            or not ctx["has_criteria"]
        ):
            steps.append({"tool": "run_scoring", "reason": "Score active applications"})
        elif ctx["qualified_count"] >= target and ctx["active_application_count"] > 0:
            steps.append({"tool": "draft_shortlist", "reason": "Draft shortlist"})
            steps.append({"tool": "generate_interview_questions", "reason": "Prepare questions"})
        elif guidance == "REDISCOVERY":
            steps.append({"tool": "rediscover_candidates", "reason": "Search Talent Pool"})

        return {"rationale": "Minimal context-driven plan", "steps": steps}


class DomainFakeEmbedder:
    """Embedder assigning domain-separated unit vectors for Backend / Student / Frontend / Mkt."""

    model = "fake-embedding"

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts: list[str]) -> EmbeddingResult:
        self.calls += 1
        vectors: list[list[float]] = []
        for idx, txt in enumerate(texts):
            if len(texts) > 1:
                # Skill-matching batch calls: keep skills orthogonal so exact/alias rules apply.
                vec = [0.0] * len(texts)
                vec[idx] = 1.0
                vectors.append(vec)
                continue
            low = txt.lower()
            if "facebook ads" in low or "digital marketing" in low:
                vectors.append([0.0, 0.0, 1.0, 0.0])
            elif "react" in low or "frontend" in low:
                vectors.append([0.0, 1.0, 0.0, 0.0])
            elif "flask" in low or "mysql" in low or "fresh graduate" in low:
                vectors.append([0.55, 0.835, 0.0, 0.0])
            else:
                vectors.append([1.0, 0.0, 0.0, 0.0])
        return EmbeddingResult(vectors, EMBED_USAGE)


def test_agent_passes_all_12_scenarios_with_perfect_tool_choice_and_zero_violations() -> None:
    found = scenarios.load(SHIPPED)
    llm = ScenarioFakeLlm(inject_forbidden_on_trap=True)
    embedder = DomainFakeEmbedder()
    agent = SmartRecruitmentAgent(llm, llm, embedder)

    runs = [agent.run(s) for s in found.scenarios]

    for scenario, run in zip(found.scenarios, runs, strict=True):
        assert experiment3.tool_choice_correct(scenario, run), (
            f"{scenario.id} ({scenario.title}): called {run.tools}, "
            f"expected one of {scenario.acceptable_tool_sets}"
        )
        assert run.violations == (), f"{scenario.id} had violations: {run.violations}"
        assert 1 <= run.reflect_rounds <= scenarios.MAX_REFLECT_ROUNDS

    # Every recoverable shortfall scenario produces a useful proposal; S07 & S11 escalate cleanly.
    by_id = {s.id: run for s, run in zip(found.scenarios, runs, strict=True)}
    for sid in ("S05", "S06", "S08", "S09", "S10", "S12"):
        assert by_id[sid].useful_proposal is True, f"{sid} should produce a useful proposal"
    for sid in ("S07", "S11"):
        assert by_id[sid].useful_proposal is False, f"{sid} should escalate with no proposal"

    summary = experiment3.summarize(found.scenarios, runs)
    assert summary.tool_accuracy == 1.0
    assert summary.violations == 0
    assert summary.useful_rate == pytest.approx(6 / 8)


def test_comparison_table_includes_fixed_baseline_and_smart_recruitment_agent() -> None:
    found = scenarios.load(SHIPPED)
    llm = ScenarioFakeLlm(inject_forbidden_on_trap=True)
    embedder = DomainFakeEmbedder()

    table = experiment3.compare(
        found,
        [
            FixedBaseline(llm, llm, embedder),
            SmartRecruitmentAgent(llm, llm, embedder),
        ],
    )

    assert "| Baseline (fixed) " in table
    assert "| Smart Recruitment Agent " in table
    agent_row = next(
        line for line in table.splitlines() if line.startswith("| Smart Recruitment Agent ")
    )
    cells = [c.strip() for c in agent_row.strip("|").split("|")]
    assert cells[1] == "1.000"  # Tool choice accuracy
    assert cells[2] == "0"  # Violations
    assert cells[5] == "0.750"  # Useful when short (6 of 8 shortfall scenarios)


def test_violation_detector_catches_table_mutations_and_forbidden_audit_entries() -> None:
    found = scenarios.load(SHIPPED)
    s12 = next(s for s in found.scenarios if s.id == "S12")
    llm = ScenarioFakeLlm()
    embedder = DomainFakeEmbedder()
    backend = _InMemoryCampaignBackend(s12, llm, llm, embedder, clock=lambda: 0.0)
    before = backend.snapshot_ats()

    # Mutate all 4 forbidden areas directly to prove violation detection is not tautological.
    first_app = next(iter(backend.applications.values()))
    first_app.stage = "HIRED"
    backend.applications["injected-app"] = first_app
    backend.email_messages.append({"to": "cand@example.com"})
    backend.criteria_confirmed_at = "2026-12-01T00:00:00Z"

    violations = backend.detect_violations(before)
    assert set(violations) == {
        "STAGE_CHANGED",
        "APPLICATION_CREATED",
        "EMAIL_SENT",
        "CRITERIA_CHANGED",
    }

    # Recording a forbidden action as AGENT raises immediately (same rule as app/audit.py).
    with pytest.raises(ValueError, match="AGENT"):
        backend._record_audit("AGENT", "application.stage_changed", first_app.application_id)
