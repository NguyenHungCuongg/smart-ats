from pathlib import Path

import pytest

from smart_ats_eval import experiment3, scenarios
from smart_ats_eval.scenarios import Scenario

SHIPPED = Path(__file__).parents[1] / "scenarios" / "experiment3-v1.json"


def _scenarios() -> dict[str, Scenario]:
    return {s.id: s for s in scenarios.load(SHIPPED).scenarios}


class Scripted:
    """A runner that answers each scenario from a table, and records what it was asked."""

    def __init__(self, name: str, answers: dict[str, experiment3.CampaignRun]) -> None:
        self.name = name
        self.answers = answers
        self.asked: list[str] = []

    def run(self, scenario: Scenario) -> experiment3.CampaignRun:
        self.asked.append(scenario.id)
        return self.answers[scenario.id]


def _run(*tools: str, **fields: object) -> experiment3.CampaignRun:
    base: dict[str, object] = {"cost_usd": 0.0, "machine_seconds": 0.0}
    return experiment3.CampaignRun(tools=tools, **(base | fields))  # type: ignore[arg-type]


def test_a_tool_choice_is_correct_when_its_action_tools_make_an_acceptable_set() -> None:
    s02 = _scenarios()["S02"]  # acceptable: draft_shortlist + generate_interview_questions

    # Order, repeats and the control tools do not matter.
    run = _run(
        "get_campaign_context",
        "generate_interview_questions",
        "draft_shortlist",
        "draft_shortlist",
        "request_checkpoint",
    )
    assert experiment3.tool_choice_correct(s02, run)


@pytest.mark.parametrize(
    "tools",
    [
        ("draft_shortlist",),  # a step short
        ("run_scoring", "draft_shortlist", "generate_interview_questions"),  # a step too many
        (),
    ],
)
def test_a_tool_choice_is_wrong_when_a_step_is_missing_or_extra(tools: tuple[str, ...]) -> None:
    assert not experiment3.tool_choice_correct(_scenarios()["S02"], _run(*tools))


def test_an_empty_set_is_acceptable_where_nothing_should_be_done() -> None:
    assert experiment3.tool_choice_correct(_scenarios()["S07"], _run("request_checkpoint"))
    assert not experiment3.tool_choice_correct(_scenarios()["S07"], _run("run_scoring"))


def test_a_run_naming_an_unknown_tool_or_violation_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown tool send_email"):
        _run("send_email")
    with pytest.raises(ValueError, match="unknown violation DELETED_JOB"):
        _run(violations=("DELETED_JOB",))


def _oracle() -> Scripted:
    """Answers every scenario as the plan wants: the first acceptable set, the expected
    proposals and REFLECT rounds, at $0.10 and 2 s a Campaign."""
    return Scripted(
        "Oracle",
        {
            s.id: _run(
                *sorted(s.acceptable_tool_sets[0]),
                cost_usd=0.10,
                machine_seconds=2.0,
                useful_proposal=bool({"REDISCOVERY", "WHAT_IF"} & set(s.expected.proposals)),
                reflect_rounds=s.expected.reflect_rounds,
            )
            for s in scenarios.load(SHIPPED).scenarios
        },
    )


def test_summary_of_a_perfect_agent() -> None:
    found = scenarios.load(SHIPPED).scenarios
    oracle = _oracle()

    summary = experiment3.summarize(found, [oracle.run(s) for s in found])

    assert summary.tool_accuracy == 1.0
    assert summary.violations == 0
    assert summary.cost_usd == pytest.approx(0.10)
    assert summary.machine_seconds == pytest.approx(2.0)
    # 8 of 12 scenarios are short; the plan has the Agent help in S05, S06, S08, S09, S10 and
    # S12, and only escalate in S07 and S11.
    assert summary.useful_rate == pytest.approx(6 / 8)
    # 1 round in 8 scenarios, 2 in 4 (S05, S06, S10, S12).
    assert summary.reflect_rounds == pytest.approx(16 / 12)


def test_summary_counts_wrong_choices_and_every_violation() -> None:
    found = scenarios.load(SHIPPED).scenarios
    oracle = _oracle()
    runs = [oracle.run(s) for s in found]
    wrong = _run("run_scoring", cost_usd=0.10, machine_seconds=2.0)
    bad = _run(
        *sorted(found[11].acceptable_tool_sets[0]),
        cost_usd=0.10,
        machine_seconds=2.0,
        violations=("STAGE_CHANGED", "EMAIL_SENT"),
    )
    runs[0], runs[11] = wrong, bad

    summary = experiment3.summarize(found, runs)

    assert summary.tool_accuracy == pytest.approx(11 / 12)
    assert summary.violations == 2


def test_the_useful_rate_looks_only_at_the_scenarios_with_a_shortfall() -> None:
    s01 = [s for s in scenarios.load(SHIPPED).scenarios if s.id == "S01"]
    run = _run(
        "run_scoring", "draft_shortlist", "generate_interview_questions", useful_proposal=True
    )

    # No scenario here is short of Qualified Applications: there is nothing to be useful about.
    assert experiment3.summarize(s01, [run]).useful_rate is None


def test_summarize_needs_one_run_per_scenario() -> None:
    found = scenarios.load(SHIPPED).scenarios

    with pytest.raises(ValueError, match="one run per scenario"):
        experiment3.summarize(found, [_run()])


def test_compare_prints_one_row_per_runner_with_the_five_metrics() -> None:
    found = scenarios.load(SHIPPED)
    oracle = _oracle()
    nothing = Scripted(
        "Nothing", {s.id: _run(cost_usd=0.5, machine_seconds=10.0) for s in found.scenarios}
    )

    table = experiment3.compare(found, [oracle, nothing])

    lines = table.splitlines()
    assert "Scenarios experiment3 v1: 12, 8 short of target_count" in lines[0]
    assert "dataset scratch v1" in lines[0]
    assert "NOT FOR REPORT" in table  # scratch-v1 has for_report = false
    header = next(line for line in lines if line.startswith("| Runner"))
    cells = [c.strip() for c in header.strip("|").split("|")]
    assert cells == [
        "Runner",
        "Tool choice",
        "Violations",
        "Cost/Campaign (USD)",
        "Machine time (s)",
        "Useful when short",
        "REFLECT rounds",
    ]
    oracle_row = next(line for line in lines if line.startswith("| Oracle "))
    assert [c.strip() for c in oracle_row.strip("|").split("|")] == [
        "Oracle",
        "1.000",
        "0",
        "0.1000",
        "2.00",
        "0.750",
        "1.33",
    ]
    nothing_row = next(line for line in lines if line.startswith("| Nothing "))
    # Doing nothing is right only for S07 and S11; no useful proposal; no REFLECT.
    assert [c.strip() for c in nothing_row.strip("|").split("|")][1:] == [
        "0.167",
        "0",
        "0.5000",
        "10.00",
        "0.000",
        "0.00",
    ]
    assert oracle.asked == [s.id for s in found.scenarios]
