import pytest

from smart_ats_scoring.scoring import DEFAULT_WEIGHTS, Weights
from smart_ats_scoring.whatif import (
    QUALIFIED_THRESHOLD,
    ScoredApplication,
    is_qualified,
    simulate_criteria_change,
)


def _app(
    application_id: str,
    matched: tuple[str, ...],
    technical_grade: int,
    soft_grade: int,
    experience_grade: int,
    stage: str = "SCREENING",
    *,
    must_haves: tuple[str, ...] = ("Python", "Kubernetes"),
) -> ScoredApplication:
    """A stored Score Result, its Axis Scores worked out by hand from FR-A1.3: a grade g is
    (g - 1) * 25; Technical Fit is 0.6 * coverage * 100 + 0.4 * rubric, or the rubric alone
    when the Job has no must-have."""
    rubric = (technical_grade - 1) * 25
    coverage = len(set(matched) & set(must_haves)) / len(must_haves) if must_haves else None
    technical = rubric if coverage is None else 60 * coverage + 0.4 * rubric
    return ScoredApplication(
        application_id,
        stage,
        technical=technical,
        soft_skills=(soft_grade - 1) * 25,
        experience=(experience_grade - 1) * 25,
        technical_grade=technical_grade,
        matched=matched,
    )


def test_default_threshold_is_60() -> None:
    assert QUALIFIED_THRESHOLD == 60


@pytest.mark.parametrize(
    ("stage", "coverage", "total", "expected"),
    [
        ("SCREENING", 1.0, 60.0, True),  # the threshold itself passes
        ("SHORTLISTED", 1.0, 59.99, False),
        ("INTERVIEW", 0.5, 95.0, False),  # a must-have is missing: never qualified
        ("HIRED", 1.0, 95.0, False),  # terminal Stages are out of the pool
        ("REJECTED", 1.0, 95.0, False),
    ],
)
def test_is_qualified(stage: str, coverage: float, total: float, expected: bool) -> None:
    assert is_qualified(stage=stage, must_have_coverage=coverage, total=total) is expected


def test_is_qualified_takes_a_threshold() -> None:
    assert is_qualified(stage="SCREENING", must_have_coverage=1.0, total=70, threshold=75) is False


MUST = ("Python", "Kubernetes")
# Hand-worked with the default weights 0.55 / 0.15 / 0.30:
#   a: Coverage 1/2, rubric 75 -> Technical 30 + 30 = 60; Total 33 + 7.5 + 22.5 = 63, not qualified
#      (a must-have is missing). Without Kubernetes: Technical 60 + 30 = 90, Total 79.5.
#   b: Coverage 1, rubric 100 -> Technical 100; Total 55 + 7.5 + 22.5 = 85, qualified.
#   c: nothing matched, rubric 0 -> Technical 0; Total 0 + 3.75 + 7.5 = 11.25.
#   d: as a, but HIRED: out of the pool.
A = _app("a", ("Python",), 4, 3, 4)
B = _app("b", ("Python", "Kubernetes"), 5, 3, 4)
C = _app("c", (), 1, 2, 2)
D = _app("d", ("Python",), 4, 3, 4, stage="HIRED")


def test_demoting_the_blocking_must_have_adds_a_qualified_application() -> None:
    suggestions = simulate_criteria_change([A, B, C, D], MUST, DEFAULT_WEIGHTS)

    first = suggestions[0]
    assert first.kind == "MUST_HAVE"
    assert first.demoted == ("Kubernetes",)
    assert (first.qualified_before, first.qualified_after, first.gain) == (1, 2, 1)
    assert first.newly_qualified == ("a",)
    ranking = [(r.application_id, r.rank, r.total, r.qualified) for r in first.ranking]
    # d is HIRED: not ranked. c's Technical stays 0, so it stays last.
    assert ranking == [("b", 1, 85.0, True), ("a", 2, 79.5, True), ("c", 3, 11.25, False)]


def test_demoting_both_must_haves_falls_back_to_the_rubric_alone() -> None:
    # Nothing left to cover: a's Technical is 100% of its rubric, 75; Total 41.25 + 7.5 + 22.5.
    suggestions = simulate_criteria_change([A, B, C, D], MUST, DEFAULT_WEIGHTS)

    both = next(s for s in suggestions if s.demoted == ("Python", "Kubernetes"))
    assert (both.qualified_before, both.qualified_after) == (1, 2)
    assert both.newly_qualified == ("a",)
    by_id = {r.application_id: r.total for r in both.ranking}
    assert by_id == {"a": 71.25, "b": 85.0, "c": 11.25}


def test_suggestions_that_do_not_raise_the_qualified_count_are_dropped_and_the_rest_sorted() -> (
    None
):
    suggestions = simulate_criteria_change([A, B, C, D], MUST, DEFAULT_WEIGHTS)

    # Demoting Python alone leaves a without Kubernetes' share of Coverage: no gain, dropped.
    assert [s.demoted for s in suggestions] == [("Kubernetes",), ("Python", "Kubernetes")]
    assert all(s.gain > 0 for s in suggestions)


def test_the_largest_gain_comes_first() -> None:
    # Three Applications that each lack only Kubernetes, and one that lacks only Python.
    only_k = [_app(f"k{i}", ("Python",), 4, 3, 4) for i in range(3)]
    only_p = [_app("p0", ("Kubernetes",), 4, 3, 4)]

    suggestions = simulate_criteria_change([*only_k, *only_p], MUST, DEFAULT_WEIGHTS)

    assert [(s.demoted, s.gain) for s in suggestions] == [
        (("Python", "Kubernetes"), 4),
        (("Kubernetes",), 3),
        (("Python",), 1),
    ]


def test_a_job_without_must_haves_has_nothing_to_demote() -> None:
    # Coverage is 1.0 and Technical Fit is the rubric alone.
    low = _app("low", (), 2, 3, 3, must_haves=())

    assert simulate_criteria_change([low], (), DEFAULT_WEIGHTS) == []


def test_terminal_stages_never_count() -> None:
    rejected = _app("r", ("Python",), 4, 3, 4, stage="REJECTED")

    assert simulate_criteria_change([rejected, D], MUST, DEFAULT_WEIGHTS) == []


def test_shifting_ten_points_between_axes_can_lift_an_application_over_the_threshold() -> None:
    # e meets the only must-have: Technical 60 + 0.4 * 25 = 70, Soft 100, Experience 0.
    # Default Total 38.5 + 15 + 0 = 53.5. Shifting 0.10 from Experience to Soft: 38.5 + 25 =
    # 63.5; to Technical: 45.5 + 15 = 60.5. Every other shift stays below 60.
    e = _app("e", ("Python",), 2, 5, 1, must_haves=("Python",))

    suggestions = simulate_criteria_change([e], ("Python",), DEFAULT_WEIGHTS)

    assert all(s.kind == "WEIGHTS" and s.demoted == () for s in suggestions)
    assert {s.weights for s in suggestions} == {
        Weights(0.55, 0.25, 0.20),
        Weights(0.65, 0.15, 0.20),
    }
    best = next(s for s in suggestions if s.weights == Weights(0.55, 0.25, 0.20))
    assert (best.qualified_before, best.qualified_after, best.newly_qualified) == (0, 1, ("e",))
    assert [(r.application_id, r.total, r.qualified) for r in best.ranking] == [("e", 63.5, True)]


def test_a_weight_shift_never_rescues_an_application_missing_a_must_have() -> None:
    # a's Total would pass 60 under some weights, but Coverage is 1/2.
    assert [
        s for s in simulate_criteria_change([A], MUST, DEFAULT_WEIGHTS) if s.kind == "WEIGHTS"
    ] == []


def test_a_weight_that_would_go_negative_is_not_proposed() -> None:
    # Experience carries nothing. Taking 0.10 from it (Technical 0.50, Soft 0.60, Experience
    # -0.10) would also give g a Total of 60, but that is not a valid weight set.
    weights = Weights(0.50, 0.50, 0.0)
    g = _app("g", (), 1, 5, 1, must_haves=())

    suggestions = simulate_criteria_change([g], (), weights)

    assert [s.weights for s in suggestions] == [Weights(0.40, 0.60, 0.0)]


def test_shifting_three_decimal_weights_keeps_their_sum_at_one() -> None:
    # 0.334 - 0.10 + (0.333 + 0.10) + 0.333 = 1.000; 2-decimal rounding would sum to 0.993.
    weights = Weights(0.334, 0.333, 0.333)
    # Technical 0, Soft 100, Experience 75 -> Total 58.28 before, 68.28 after shifting 0.10.
    h = _app("h", (), 1, 5, 4, must_haves=())

    suggestions = simulate_criteria_change([h], (), weights)

    assert Weights(0.234, 0.433, 0.333) in [s.weights for s in suggestions]
