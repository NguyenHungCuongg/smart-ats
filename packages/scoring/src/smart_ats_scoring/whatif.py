"""Qualified Applications and the deterministic What-if Suggestion (FR-A0, FR-A1.3, ADR-0006).

Pure functions over stored Score Results: no LLM, no Embedder, no database.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations, permutations
from typing import Literal

from smart_ats_scoring.scoring import Weights, technical_score

# FR-A0: the minimum Total (0-100) of a qualified Application.
QUALIFIED_THRESHOLD = 60.0
# The Stages an Application ends in (FR-A3.2): out of the pool, never qualified.
TERMINAL_STAGES = frozenset({"HIRED", "REJECTED"})
# A What-if Suggestion demotes at most this many must-have skills at once.
MAX_DEMOTED = 2
# A WEIGHTS suggestion moves this share of the Total from one Axis to another.
WEIGHT_STEP = 0.10


def is_qualified(
    *,
    stage: str,
    must_have_coverage: float,
    total: float,
    threshold: float = QUALIFIED_THRESHOLD,
) -> bool:
    """The one rule for a `SCORED` Application to count as qualified: not in a terminal
    Stage, every must-have met (a Job without any has Coverage 1.0) and a Total at or above
    the threshold."""
    return stage not in TERMINAL_STAGES and must_have_coverage >= 1.0 and total >= threshold


@dataclass(frozen=True)
class ScoredApplication:
    """What a Score Result stores that the simulation reads (`score_results`, ERD §5)."""

    application_id: str
    stage: str
    technical: float
    soft_skills: float
    experience: float
    """The Axis Scores, 0-100, as stored."""
    technical_grade: int
    """The raw 1-5 rubric grade of the Technical axis (`rubric_grades`)."""
    matched: tuple[str, ...]
    """The must-have skills matched (`must_have_detail.matched`)."""


@dataclass(frozen=True)
class RankedApplication:
    application_id: str
    rank: int
    total: float
    qualified: bool


@dataclass(frozen=True)
class WhatIfSuggestion:
    """A criteria change and what it would do to the qualified Applications."""

    kind: Literal["MUST_HAVE", "WEIGHTS"]
    demoted: tuple[str, ...]
    """The must-have skills that would become nice-to-have; empty for a WEIGHTS suggestion."""
    weights: Weights | None
    """The Axis weights that would apply, for a WEIGHTS suggestion."""
    qualified_before: int
    qualified_after: int
    newly_qualified: tuple[str, ...]
    """Application ids that are not qualified now and would be, best first."""
    ranking: tuple[RankedApplication, ...]
    """The hypothetical ranking of every Application not in a terminal Stage."""

    @property
    def gain(self) -> int:
        return self.qualified_after - self.qualified_before


def _coverage(app: ScoredApplication, must_haves: Sequence[str]) -> float:
    # A Job without must-have skills asks for nothing, so nothing is missing.
    return len(set(app.matched) & set(must_haves)) / len(must_haves) if must_haves else 1.0


def _total(app: ScoredApplication, technical: float, weights: Weights) -> float:
    return round(
        weights.technical * technical
        + weights.soft_skills * app.soft_skills
        + weights.experience * app.experience,
        2,
    )


def _rank(
    apps: Sequence[ScoredApplication],
    must_haves: Sequence[str],
    weights: Weights,
    technical: dict[str, float],
    threshold: float,
) -> tuple[RankedApplication, ...]:
    scored = [
        (app.application_id, _total(app, technical[app.application_id], weights), app)
        for app in apps
    ]
    scored.sort(key=lambda item: (-item[1], item[0]))
    return tuple(
        RankedApplication(
            application_id,
            rank,
            total,
            is_qualified(
                stage=app.stage,
                must_have_coverage=_coverage(app, must_haves),
                total=total,
                threshold=threshold,
            ),
        )
        for rank, (application_id, total, app) in enumerate(scored, 1)
    )


def simulate_criteria_change(
    scores: Sequence[ScoredApplication],
    must_haves: Sequence[str],
    weights: Weights,
    threshold: float = QUALIFIED_THRESHOLD,
) -> list[WhatIfSuggestion]:
    """The criteria changes that raise the number of qualified Applications, recomputed from
    the stored scores alone: 0 LLM calls, 0 Embedder calls.

    A demoted must-have skill becomes nice-to-have: Coverage is recomputed over the skills
    left, Technical Fit as 60% Coverage and 40% rubric (the rubric alone when none is left,
    FR-A1.3) and the Total from the stored Axis Scores. Applications in a terminal Stage
    are out of the pool. Best first: the largest gain, then the fewest demoted skills.
    """
    pool = [app for app in scores if app.stage not in TERMINAL_STAGES]
    stored = {app.application_id: app.technical for app in pool}
    before = _rank(pool, must_haves, weights, stored, threshold)
    qualified_before = {r.application_id for r in before if r.qualified}

    blocking = [m for m in must_haves if any(m not in app.matched for app in pool)]
    suggestions: list[WhatIfSuggestion] = []

    def add_if_improved(
        kind: Literal["MUST_HAVE", "WEIGHTS"],
        demoted: tuple[str, ...],
        candidate_weights: Weights | None,
        ranking: tuple[RankedApplication, ...],
    ) -> None:
        qualified_after = [r.application_id for r in ranking if r.qualified]
        if len(qualified_after) > len(qualified_before):
            suggestions.append(
                WhatIfSuggestion(
                    kind,
                    demoted,
                    candidate_weights,
                    len(qualified_before),
                    len(qualified_after),
                    tuple(a for a in qualified_after if a not in qualified_before),
                    ranking,
                )
            )

    for size in range(1, MAX_DEMOTED + 1):
        for demoted in combinations(blocking, size):
            left = [m for m in must_haves if m not in demoted]
            technical = {
                app.application_id: technical_score(
                    _coverage(app, left), bool(left), app.technical_grade
                )
                for app in pool
            }
            add_if_improved(
                "MUST_HAVE", demoted, None, _rank(pool, left, weights, technical, threshold)
            )

    # Shifting weight between Axes, on the Axis Scores as stored. Coverage is unchanged, so
    # this can only lift an Application that already meets every must-have.
    axes = ("technical", "soft_skills", "experience")
    for source, target in permutations(axes, 2):
        shifted = {axis: getattr(weights, axis) for axis in axes}
        shifted[source] = round(shifted[source] - WEIGHT_STEP, 6)
        shifted[target] = round(shifted[target] + WEIGHT_STEP, 6)
        if shifted[source] < 0:
            continue
        new = Weights(**shifted)
        add_if_improved("WEIGHTS", (), new, _rank(pool, must_haves, new, stored, threshold))
    # Weights are one change; demoting is as many changes as it demotes skills.
    suggestions.sort(key=lambda s: (-s.gain, len(s.demoted) or 1))
    return suggestions
