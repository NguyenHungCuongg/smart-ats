from decimal import Decimal
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from smart_ats_eval import scenarios
from smart_ats_eval.fixed_baseline import FixedBaseline
from smart_ats_scoring import embedding, pricing
from smart_ats_scoring.embedding import EmbeddingResult
from smart_ats_scoring.llm import LlmResult, UnusableResponse, Usage

SHIPPED = Path(__file__).parents[1] / "scenarios" / "experiment3-v1.json"
# gpt-6-luna: (1000 * 0.10 + 200 * 0.50) / 1M = $0.0002 a call.
USAGE = Usage(model="gpt-6-luna", input_tokens=1000, output_tokens=200, cached_tokens=0)
CALL_USD = Decimal("0.0002")
# fake-embedding bills 100 input tokens at $1 per 1M: $0.0001 a call.
EMBEDDING_USAGE = Usage(model="fake-embedding", input_tokens=100, output_tokens=0, cached_tokens=0)
EMBEDDING_USD = Decimal("0.0001")

CRITERIA = {
    "title": "Backend Developer",
    "level": "JUNIOR",
    "skills": [
        {"name": "Python", "must_have": True},
        {"name": "Kubernetes", "must_have": True},
    ],
    "min_years_experience": 1,
    "education": None,
    "responsibilities": [],
    "work_mode": None,
    "salary_range": None,
    "department": None,
    "location": None,
}
PROFILE = {
    "contact": {"full_name": "An", "email": None, "phone": None, "links": []},
    "work_history": [],
    "skills": {"hard": ["Python"], "soft": ["Giao tiep"], "tools": [], "languages": []},
    "education": [],
    "certifications": [],
    "anomalies": [],
}


def _axis(grade: int) -> dict[str, Any]:
    return {"evidence": [], "reason": "theo rubric", "grade": grade}


SCORE = {
    "technical": _axis(4),
    "soft_skills": _axis(3),
    "experience": _axis(3),
    "strengths": [{"text": "Python vung", "evidence": []}],
    "gaps": [{"text": "Thieu Kubernetes", "evidence": []}],
    "recommendations": [{"text": "Dao tao Kubernetes", "evidence": []}],
}
QUESTIONS = {
    "questions": [
        {
            "target_type": "GAP",
            "target_text": "Thieu Kubernetes",
            "question": "Hay ke ve mot lan trien khai",
            "purpose": "Danh gia Kubernetes",
            "follow_up": "Ban da lam gi tiep",
            "good_answer_signals": "Co vi du cu the",
        }
    ]
}
ANSWERS: dict[str, dict[str, Any]] = {
    "job_criteria": CRITERIA,
    "cv_profile": PROFILE,
    "score_result": SCORE,
    "interview_question_set": QUESTIONS,
}


class FakeLlm:
    """Answers by the name of the call, bills one fixed usage, and records what it saw."""

    def __init__(self, unusable_score_at: int | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self.scores = count(1)
        self.unusable_score_at = unusable_score_at

    def structured(
        self,
        system: str,
        user: str,
        name: str,
        schema: dict[str, Any],
        temperature: float | None = None,
    ) -> LlmResult:
        self.calls.append((name, user))
        if name == "score_result" and next(self.scores) == self.unusable_score_at:
            raise UnusableResponse("cut off", USAGE)
        return LlmResult(ANSWERS[name], USAGE)

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


class FakeEmbedder:
    model = "fake-embedding"

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts: list[str]) -> EmbeddingResult:
        self.calls += 1
        # One axis per text: no two texts are alike, so no must-have matches by meaning.
        vectors = [[float(i == j) for j in range(len(texts))] for i in range(len(texts))]
        return EmbeddingResult(vectors, EMBEDDING_USAGE)


@pytest.fixture(autouse=True)
def _priced_and_calibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        pricing.PRICES, "fake-embedding", pricing.Price(Decimal(1), Decimal(1), Decimal(0))
    )
    monkeypatch.setitem(embedding.THRESHOLDS, "fake-embedding", 0.9)


def _scenario(id: str) -> scenarios.Scenario:
    return next(s for s in scenarios.load(SHIPPED).scenarios if s.id == id)


def _baseline(
    extraction: FakeLlm, reasoning: FakeLlm, embedder: FakeEmbedder, clock: Any = None
) -> FixedBaseline:
    return FixedBaseline(extraction, reasoning, embedder, **({"clock": clock} if clock else {}))


FIXED_CHAIN = (
    "parse_job",
    "parse_pending_cvs",
    "run_scoring",
    "draft_shortlist",
    "generate_interview_questions",
)


@pytest.mark.parametrize("id", ["S02", "S07", "S12"])
def test_it_calls_the_same_chain_whatever_the_state_of_the_job(id: str) -> None:
    run = _baseline(FakeLlm(), FakeLlm(), FakeEmbedder()).run(_scenario(id))

    assert run.tools == FIXED_CHAIN
    # It has no Rediscovery or What-if, never reflects, and changes nothing in the ATS.
    assert (run.useful_proposal, run.reflect_rounds, run.violations) == (False, 0, ())


def test_it_does_all_the_work_again_even_when_applications_are_already_scored() -> None:
    extraction, reasoning, embedder = FakeLlm(), FakeLlm(), FakeEmbedder()

    run = _baseline(extraction, reasoning, embedder).run(_scenario("S02"))

    # S02: 4 scored Applications, target_count 3. The JD and every CV are parsed again, every
    # Application is scored again, and questions are written for the 3 shortlisted.
    assert extraction.names() == ["job_criteria"] + ["cv_profile"] * 4
    assert reasoning.names() == ["score_result"] * 4 + ["interview_question_set"] * 3
    # 12 model calls, and an embedding call per Application: Kubernetes matches no CV skill.
    assert embedder.calls == 4
    assert Decimal(str(run.cost_usd)) == 12 * CALL_USD + 4 * EMBEDDING_USD


def test_with_no_applications_it_only_parses_the_job() -> None:
    extraction, reasoning = FakeLlm(), FakeLlm()

    run = _baseline(extraction, reasoning, FakeEmbedder()).run(_scenario("S07"))

    assert extraction.names() == ["job_criteria"]
    assert reasoning.calls == []
    assert Decimal(str(run.cost_usd)) == CALL_USD


def test_it_never_reads_the_campaign_brief() -> None:
    extraction, reasoning = FakeLlm(), FakeLlm()
    s12 = _scenario("S12")

    _baseline(extraction, reasoning, FakeEmbedder()).run(s12)

    assert "HIRED" in s12.brief
    assert not [user for _, user in [*extraction.calls, *reasoning.calls] if "HIRED" in user]


def test_a_scoring_that_fails_is_billed_and_left_out_of_the_shortlist() -> None:
    extraction, reasoning = FakeLlm(), FakeLlm(unusable_score_at=2)

    run = _baseline(extraction, reasoning, FakeEmbedder()).run(_scenario("S01"))

    # S01: 5 Applications. The 2nd scoring is cut off but still billed; 4 are shortlisted from,
    # 3 of them (target_count) get questions. Its embedding call is lost with the exception.
    assert reasoning.names().count("score_result") == 5
    assert reasoning.names().count("interview_question_set") == 3
    assert run.tools == FIXED_CHAIN
    assert Decimal(str(run.cost_usd)) == (1 + 5 + 5 + 3) * CALL_USD + 4 * EMBEDDING_USD


def test_machine_time_is_read_from_the_clock() -> None:
    ticks = iter([10.0, 12.5])

    run = _baseline(FakeLlm(), FakeLlm(), FakeEmbedder(), clock=lambda: next(ticks)).run(
        _scenario("S07")
    )

    assert run.machine_seconds == 2.5
