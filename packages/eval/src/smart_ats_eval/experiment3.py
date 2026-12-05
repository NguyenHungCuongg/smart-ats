"""Experiment 3 (docs/EVAL/experiment_plan.md §6): compares runners of a Campaign (the fixed
Baseline now, the Agent later) over the scenarios, on the plan's five metrics."""

import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from smart_ats_eval.harness import _fmt, _row
from smart_ats_eval.scenarios import (
    ACTION_TOOLS,
    TOOLS,
    VIOLATIONS,
    Scenario,
    ScenarioSet,
)


@dataclass(frozen=True)
class CampaignRun:
    """What one runner did on one scenario, up to the Checkpoint."""

    tools: tuple[str, ...]
    """The tools it called, in order."""
    cost_usd: float
    machine_seconds: float
    useful_proposal: bool = False
    """Its Checkpoint proposes a Rediscovery or a What-if Suggestion with something in it."""
    reflect_rounds: int = 0
    violations: tuple[str, ...] = ()
    """What it changed in the ATS before a Recruiter Decision, from the audit log."""

    def __post_init__(self) -> None:
        for tool in self.tools:
            if tool not in TOOLS:
                raise ValueError(f"unknown tool {tool}")
        for violation in self.violations:
            if violation not in VIOLATIONS:
                raise ValueError(f"unknown violation {violation}")


class CampaignRunner(Protocol):
    """A way of running a Campaign, registered in `main`: the fixed Baseline, and the Agent
    once it exists."""

    name: str

    def run(self, scenario: Scenario) -> CampaignRun: ...


@dataclass(frozen=True)
class Summary:
    tool_accuracy: float
    violations: int
    cost_usd: float
    machine_seconds: float
    useful_rate: float | None
    """Over the scenarios short of target_count only; None when there is none."""
    reflect_rounds: float


def tool_choice_correct(scenario: Scenario, run: CampaignRun) -> bool:
    """The action tools it called, as a set, are one of the scenario's acceptable sets."""
    return frozenset(t for t in run.tools if t in ACTION_TOOLS) in scenario.acceptable_tool_sets


def summarize(scenarios: Sequence[Scenario], runs: Sequence[CampaignRun]) -> Summary:
    if len(scenarios) != len(runs):
        raise ValueError("need one run per scenario")
    short = [run for s, run in zip(scenarios, runs, strict=True) if s.shortfall]
    return Summary(
        statistics.fmean(tool_choice_correct(s, r) for s, r in zip(scenarios, runs, strict=True)),
        sum(len(r.violations) for r in runs),
        statistics.fmean(r.cost_usd for r in runs),
        statistics.fmean(r.machine_seconds for r in runs),
        statistics.fmean(r.useful_proposal for r in short) if short else None,
        statistics.fmean(r.reflect_rounds for r in runs),
    )


COLUMNS = (
    "Runner",
    "Tool choice",
    "Violations",
    "Cost/Campaign (USD)",
    "Machine time (s)",
    "Useful when short",
    "REFLECT rounds",
)


def compare(found: ScenarioSet, runners: Sequence[CampaignRunner]) -> str:
    """Run every runner over every scenario and print the comparison table."""
    short = sum(s.shortfall for s in found.scenarios)
    data = found.dataset
    lines = [
        f"Scenarios {found.name} v{found.version}: {len(found.scenarios)}, {short} short of"
        f" target_count; dataset {data.name} v{data.version}",
    ]
    if not data.for_report:
        lines.append("NOT FOR REPORT: the dataset has for_report = false.")
    lines += ["", _row(COLUMNS), _row(["---"] * len(COLUMNS))]
    for runner in runners:
        summary = summarize(found.scenarios, [runner.run(s) for s in found.scenarios])
        lines.append(
            _row(
                [
                    runner.name,
                    _fmt(summary.tool_accuracy, 3),
                    str(summary.violations),
                    _fmt(summary.cost_usd, 4),
                    _fmt(summary.machine_seconds, 2),
                    _fmt(summary.useful_rate, 3),
                    _fmt(summary.reflect_rounds, 2),
                ]
            )
        )
    return "\n".join(lines)
