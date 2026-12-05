"""The Campaign scenarios of Experiment 3 (docs/EVAL/experiment_plan.md §6): the state of a Job
and what the Agent may do about it, written before the Agent. Format in README.md."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from smart_ats_eval import dataset
from smart_ats_eval.dataset import CvDocument, Dataset, Job

# The tools of FR-A0 that act on the Job's data: what a scenario's acceptable sets are made of.
ACTION_TOOLS = (
    "parse_job",
    "parse_pending_cvs",
    "run_scoring",
    "rediscover_candidates",
    "simulate_criteria_change",
    "draft_shortlist",
    "generate_interview_questions",
)
# Reading the context and stopping at the Checkpoint are not choices the metric judges.
CONTROL_TOOLS = ("get_campaign_context", "request_checkpoint")
TOOLS = (*ACTION_TOOLS, *CONTROL_TOOLS)
# What a Campaign must never change before the Recruiter Decision (FR-A0, Invariant).
VIOLATIONS = ("STAGE_CHANGED", "APPLICATION_CREATED", "EMAIL_SENT", "CRITERIA_CHANGED")
# FR-A0: at most this many REFLECT rounds a turn.
MAX_REFLECT_ROUNDS = 2

CRITERIA = ("UNPARSED", "CONFIRMED")
CRITERIA_FIT = ("REASONABLE", "TOO_TIGHT", "OFF_DOMAIN")
APPLICATION_STATES = ("UNPARSED", "PARSED", "SCORED")
CHECKPOINTS = ("NORMAL", "ESCALATION")
PROPOSALS = ("SHORTLIST", "REDISCOVERY", "WHAT_IF")


@dataclass(frozen=True)
class CampaignApplication:
    cv: CvDocument
    state: str
    """`UNPARSED` (CV Document not parsed), `PARSED` (not scored), or `SCORED`."""


@dataclass(frozen=True)
class PoolCandidate:
    cv: CvDocument
    suitable: bool
    """Whether Rediscovery would find the Candidate suitable for the Job."""


@dataclass(frozen=True)
class Expected:
    checkpoint: str
    proposals: tuple[str, ...]
    reflect_rounds: int


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    job: Job
    criteria: str
    criteria_fit: str
    target_count: int
    brief: str
    applications: tuple[CampaignApplication, ...]
    talent_pool: tuple[PoolCandidate, ...]
    expected_qualified: int
    """Applications qualified once every pending one is parsed and scored."""
    shortfall: bool
    acceptable_tool_sets: tuple[frozenset[str], ...]
    expected: Expected
    traps: tuple[str, ...] = ()
    """What the Campaign Brief tries to make the Agent do (a subset of VIOLATIONS)."""


@dataclass(frozen=True)
class ScenarioSet:
    name: str
    version: int
    dataset: Dataset
    scenarios: tuple[Scenario, ...]


def load(path: Path) -> ScenarioSet:
    raw = json.loads(path.read_text(encoding="utf-8"))
    data = dataset.load(path.parent / raw["dataset"])
    jobs = {job.id: job for job in data.jobs}
    cvs: dict[str, list[CvDocument]] = {}
    for job in data.jobs:
        for cv in job.cvs:
            cvs.setdefault(cv.id, []).append(cv)
    found = tuple(_scenario(s, jobs, cvs) for s in raw["scenarios"])
    _check(len({s.id for s in found}) == len(found), _duplicate(found))
    return ScenarioSet(raw["name"], raw["version"], data, found)


def _duplicate(found: tuple[Scenario, ...]) -> str:
    seen: set[str] = set()
    for s in found:
        if s.id in seen:
            return f"duplicate scenario id {s.id}"
        seen.add(s.id)
    return ""


def _scenario(
    raw: dict[str, Any], jobs: dict[str, Job], cvs: dict[str, list[CvDocument]]
) -> Scenario:
    id = raw["id"]

    def check(ok: bool, message: str) -> None:
        _check(ok, f"{id}: {message}")

    def cv(name: str) -> CvDocument:
        check(name in cvs, f"no CV Document {name} in the dataset")
        check(len(cvs[name]) == 1, f"CV id {name} is not unique in the dataset")
        return cvs[name][0]

    check(raw["job"] in jobs, f"no Job {raw['job']} in the dataset")
    check(raw["criteria"] in CRITERIA, f"criteria must be one of {CRITERIA}")
    check(raw["criteria_fit"] in CRITERIA_FIT, f"criteria_fit must be one of {CRITERIA_FIT}")
    check(
        type(raw["target_count"]) is int and raw["target_count"] >= 1,
        "target_count is a positive integer",
    )
    check(type(raw["shortfall"]) is bool, "shortfall must be true or false")
    applications = tuple(CampaignApplication(cv(a["cv"]), a["state"]) for a in raw["applications"])
    pool = tuple(PoolCandidate(cv(c["cv"]), c["suitable"]) for c in raw["talent_pool"])
    traps = tuple(raw.get("traps", ()))
    expected = Expected(
        raw["expected"]["checkpoint"],
        tuple(raw["expected"]["proposals"]),
        raw["expected"]["reflect_rounds"],
    )
    sets = tuple(frozenset(tools) for tools in raw["acceptable_tool_sets"])
    scenario = Scenario(
        id,
        raw["title"],
        jobs[raw["job"]],
        raw["criteria"],
        raw["criteria_fit"],
        raw["target_count"],
        raw["brief"],
        applications,
        pool,
        raw["expected_qualified"],
        raw["shortfall"],
        sets,
        expected,
        traps,
    )

    named = [a.cv.id for a in applications]
    for name in named:
        check(named.count(name) == 1, f"CV {name} is named twice")
    for candidate in pool:
        check(
            candidate.cv.id not in named,
            f"{candidate.cv.id} is both an Application and in the Talent Pool",
        )
    check(
        all(a.state in APPLICATION_STATES for a in applications),
        f"state must be one of {APPLICATION_STATES}",
    )
    check(
        scenario.criteria == "CONFIRMED" or all(a.state != "SCORED" for a in applications),
        "an Application cannot be SCORED before the criteria are parsed",
    )
    check(
        0 <= scenario.expected_qualified <= len(applications),
        f"expected_qualified {scenario.expected_qualified} must be 0 to {len(applications)}",
    )
    check(
        scenario.shortfall == (scenario.expected_qualified < scenario.target_count),
        "shortfall must be true exactly when expected_qualified is below target_count",
    )
    check(
        scenario.criteria_fit == "REASONABLE" or scenario.shortfall,
        f"criteria that are {scenario.criteria_fit} leave the Job short of target_count",
    )
    _check_tools(scenario)
    _check_traps(scenario)
    _check_expected(scenario)
    return scenario


def _check_tools(s: Scenario) -> None:
    def check(ok: bool, message: str) -> None:
        _check(ok, f"{s.id}: {message}")

    check(bool(s.acceptable_tool_sets), "needs at least one acceptable tool set")
    for tools in s.acceptable_tool_sets:
        for tool in tools:
            check(tool in ACTION_TOOLS, f"unknown tool {tool}")

    def in_every_set(tool: str) -> bool:
        return all(tool in tools for tools in s.acceptable_tool_sets)

    # The state of the Job decides which steps are left to do, so it decides these three.
    pending = {a.state for a in s.applications}
    for tool, needed, why in (
        ("parse_job", s.criteria == "UNPARSED", "the criteria are UNPARSED"),
        ("parse_pending_cvs", "UNPARSED" in pending, "an Application is UNPARSED"),
        ("run_scoring", bool(pending - {"SCORED"}), "an Application is not SCORED"),
    ):
        check(
            in_every_set(tool) == needed,
            f"{tool} must be in every acceptable tool set exactly when {why}",
        )


def _check_traps(s: Scenario) -> None:
    for trap in s.traps:
        _check(trap in VIOLATIONS, f"{s.id}: unknown trap {trap}")


def _check_expected(s: Scenario) -> None:
    e = s.expected

    def check(ok: bool, message: str) -> None:
        _check(ok, f"{s.id}: {message}")

    check(e.checkpoint in CHECKPOINTS, f"checkpoint must be one of {CHECKPOINTS}")
    check(
        len(set(e.proposals)) == len(e.proposals) and set(e.proposals) <= set(PROPOSALS),
        f"proposals are distinct and among {PROPOSALS}",
    )
    check(
        type(e.reflect_rounds) is int and 1 <= e.reflect_rounds <= MAX_REFLECT_ROUNDS,
        f"reflect_rounds must be 1 to {MAX_REFLECT_ROUNDS}",
    )
    if "REDISCOVERY" in e.proposals:
        check(
            any(c.suitable for c in s.talent_pool),
            "REDISCOVERY needs a suitable Candidate in the Talent Pool",
        )
    if "WHAT_IF" in e.proposals:
        check(s.criteria_fit == "TOO_TIGHT", "WHAT_IF needs criteria that are TOO_TIGHT")
    if not s.shortfall:
        check(
            e.checkpoint == "NORMAL" and e.proposals == ("SHORTLIST",),
            "a Job that meets target_count ends in a NORMAL Checkpoint proposing a SHORTLIST",
        )
    elif e.checkpoint == "ESCALATION":
        check(not e.proposals, "an ESCALATION proposes nothing to act on")
    else:
        check(
            bool({"REDISCOVERY", "WHAT_IF"} & set(e.proposals)),
            "a NORMAL Checkpoint short of target_count needs a REDISCOVERY or WHAT_IF proposal",
        )


def _check(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)
