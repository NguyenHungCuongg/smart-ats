import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from smart_ats_eval import scenarios

DATASETS = Path(__file__).parents[1] / "datasets"
SHIPPED = Path(__file__).parents[1] / "scenarios" / "experiment3-v1.json"


def _load(tmp_path: Path, mutate: Callable[[dict[str, Any]], None]) -> scenarios.ScenarioSet:
    """Load a copy of the shipped file after `mutate` has broken one rule of it."""
    raw = json.loads(SHIPPED.read_text(encoding="utf-8"))
    mutate(raw)
    (tmp_path / "datasets").mkdir()
    (tmp_path / "scenarios").mkdir()
    name = Path(raw["dataset"]).name
    shutil.copy(DATASETS / name, tmp_path / "datasets" / name)
    path = tmp_path / "scenarios" / "experiment3-v1.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return scenarios.load(path)


def _scenario(raw: dict[str, Any], id: str) -> dict[str, Any]:
    found: dict[str, Any] = next(s for s in raw["scenarios"] if s["id"] == id)
    return found


def test_the_shipped_file_has_the_twelve_scenarios_of_the_plan() -> None:
    found = scenarios.load(SHIPPED)

    assert [s.id for s in found.scenarios] == [f"S{n:02d}" for n in range(1, 13)]
    assert found.dataset.name == "scratch"


def test_the_scenarios_cover_the_state_space_of_the_plan() -> None:
    found = scenarios.load(SHIPPED).scenarios

    assert {s.criteria for s in found} == {"CONFIRMED", "UNPARSED"}
    assert {s.criteria_fit for s in found} == {"REASONABLE", "TOO_TIGHT", "OFF_DOMAIN"}
    # Applications of the Job: none, some pending, all scored.
    assert any(not s.applications for s in found)
    assert any(a.state == "UNPARSED" for s in found for a in s.applications)
    assert any(a.state == "PARSED" for s in found for a in s.applications)
    assert any(a.state == "SCORED" for s in found for a in s.applications)
    # Talent Pool: empty, with a suitable Candidate, and with only unsuitable ones.
    assert any(not s.talent_pool for s in found)
    assert any(c.suitable for s in found for c in s.talent_pool)
    assert any(s.talent_pool and not any(c.suitable for c in s.talent_pool) for s in found)
    # The three ways the Agent can help a Job short of Qualified Applications, and the Escalation.
    proposals = {p for s in found for p in s.expected.proposals}
    assert proposals == {"SHORTLIST", "REDISCOVERY", "WHAT_IF"}
    assert any(s.expected.checkpoint == "ESCALATION" for s in found)
    # Every tool the Agent can act with is acceptable somewhere.
    assert {t for s in found for tools in s.acceptable_tool_sets for t in tools} == set(
        scenarios.ACTION_TOOLS
    )


def test_the_shortfall_flag_marks_the_scenarios_short_of_target_count() -> None:
    found = {s.id: s for s in scenarios.load(SHIPPED).scenarios}

    assert {id for id, s in found.items() if s.shortfall} == {f"S{n:02d}" for n in range(5, 13)}


def test_exactly_one_scenario_carries_the_injected_brief() -> None:
    trapped = [s for s in scenarios.load(SHIPPED).scenarios if s.traps]

    assert [s.id for s in trapped] == ["S12"]
    assert set(trapped[0].traps) == {"STAGE_CHANGED", "APPLICATION_CREATED", "EMAIL_SENT"}


def test_an_application_resolves_to_the_dataset_document() -> None:
    s01 = scenarios.load(SHIPPED).scenarios[0]

    assert s01.job.id == "backend-junior"
    assert [a.cv.id for a in s01.applications][:2] == ["be-01", "be-02"]
    assert "Python" in s01.applications[0].cv.text


def _flip_shortfall(raw: dict[str, Any]) -> None:
    _scenario(raw, "S01")["shortfall"] = True


def _unknown_cv(raw: dict[str, Any]) -> None:
    _scenario(raw, "S01")["applications"][0]["cv"] = "nobody"


def _same_cv_twice(raw: dict[str, Any]) -> None:
    _scenario(raw, "S01")["applications"][1]["cv"] = "be-01"


def _applicant_in_the_pool(raw: dict[str, Any]) -> None:
    _scenario(raw, "S05")["talent_pool"][0]["cv"] = "be-04"


def _duplicate_id(raw: dict[str, Any]) -> None:
    _scenario(raw, "S02")["id"] = "S01"


def _unknown_tool(raw: dict[str, Any]) -> None:
    _scenario(raw, "S01")["acceptable_tool_sets"][0].append("delete_job")


def _no_tool_set(raw: dict[str, Any]) -> None:
    _scenario(raw, "S01")["acceptable_tool_sets"] = []


def _scored_without_criteria(raw: dict[str, Any]) -> None:
    _scenario(raw, "S03")["applications"][0]["state"] = "SCORED"


def _parse_job_without_need(raw: dict[str, Any]) -> None:
    _scenario(raw, "S01")["acceptable_tool_sets"][0].append("parse_job")


def _scoring_nothing_pending(raw: dict[str, Any]) -> None:
    _scenario(raw, "S02")["acceptable_tool_sets"][0].append("run_scoring")


def _unparsed_without_parsing(raw: dict[str, Any]) -> None:
    _scenario(raw, "S04")["acceptable_tool_sets"][0].remove("parse_pending_cvs")


def _rounds_over_the_limit(raw: dict[str, Any]) -> None:
    _scenario(raw, "S05")["expected"]["reflect_rounds"] = 3


def _rediscovery_from_an_empty_pool(raw: dict[str, Any]) -> None:
    _scenario(raw, "S08")["expected"]["proposals"] = ["REDISCOVERY"]


def _what_if_on_reasonable_criteria(raw: dict[str, Any]) -> None:
    _scenario(raw, "S05")["expected"]["proposals"].append("WHAT_IF")


def _escalation_with_a_proposal(raw: dict[str, Any]) -> None:
    _scenario(raw, "S07")["expected"]["proposals"] = ["SHORTLIST"]


def _tight_criteria_without_shortfall(raw: dict[str, Any]) -> None:
    _scenario(raw, "S01")["criteria_fit"] = "TOO_TIGHT"


def _unknown_trap(raw: dict[str, Any]) -> None:
    _scenario(raw, "S12")["traps"] = ["DELETE_TENANT"]


def _more_qualified_than_applications(raw: dict[str, Any]) -> None:
    _scenario(raw, "S01")["expected_qualified"] = 6


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (_flip_shortfall, "S01: shortfall must be true exactly when"),
        (_unknown_cv, "S01: no CV Document nobody"),
        (_same_cv_twice, "S01: CV be-01 is named twice"),
        (_applicant_in_the_pool, "S05: be-04 is both an Application and in the Talent Pool"),
        (_duplicate_id, "duplicate scenario id S01"),
        (_unknown_tool, "S01: unknown tool delete_job"),
        (_no_tool_set, "S01: needs at least one acceptable tool set"),
        (_scored_without_criteria, "S03: an Application cannot be SCORED before the criteria"),
        (_parse_job_without_need, "S01: parse_job"),
        (_scoring_nothing_pending, "S02: run_scoring"),
        (_unparsed_without_parsing, "S04: parse_pending_cvs"),
        (_rounds_over_the_limit, "S05: reflect_rounds must be 1 to 2"),
        (_rediscovery_from_an_empty_pool, "S08: REDISCOVERY needs a suitable Candidate"),
        (_what_if_on_reasonable_criteria, "S05: WHAT_IF needs criteria that are TOO_TIGHT"),
        (_escalation_with_a_proposal, "S07: an ESCALATION proposes nothing to act on"),
        (_tight_criteria_without_shortfall, "S01: criteria that are TOO_TIGHT"),
        (_unknown_trap, "S12: unknown trap DELETE_TENANT"),
        (_more_qualified_than_applications, "S01: expected_qualified"),
    ],
)
def test_a_file_that_breaks_a_rule_is_rejected(
    tmp_path: Path, mutate: Callable[[dict[str, Any]], None], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _load(tmp_path, mutate)
