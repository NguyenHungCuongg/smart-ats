import json
from pathlib import Path
from typing import Any

import pytest
from test_agent_runner import DomainFakeEmbedder, ScenarioFakeLlm
from test_fixed_baseline import _priced_and_calibrated  # noqa: F401

from smart_ats_eval import experiment3_cli

SHIPPED = Path(__file__).parents[1] / "scenarios" / "experiment3-v1.json"


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> tuple[ScenarioFakeLlm, DomainFakeEmbedder]:
    """OpenAI configured, every client replaced by a fake that counts its calls."""
    llm, embedder = ScenarioFakeLlm(), DomainFakeEmbedder()
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.setenv("LLM_REASONING_MODEL", "gpt-6-luna")
    monkeypatch.setenv("LLM_EXTRACTION_MODEL", "gpt-6-luna")
    monkeypatch.setenv("EMBEDDING_MODEL", "fake-embedding")
    monkeypatch.setattr(experiment3_cli, "llm_from_env", lambda model: llm)
    monkeypatch.setattr(experiment3_cli, "embedder_from_env", lambda model: embedder)
    return llm, embedder


def test_the_cli_prints_the_table_for_the_fixed_baseline_and_agent(
    provider: tuple[ScenarioFakeLlm, DomainFakeEmbedder], capsys: pytest.CaptureFixture[str]
) -> None:
    experiment3_cli.main([str(SHIPPED)])

    out = capsys.readouterr().out
    assert "Scenarios experiment3 v1: 12, 8 short of target_count" in out
    baseline_row = next(line for line in out.splitlines() if line.startswith("| Baseline (fixed) "))
    baseline_cells = [c.strip() for c in baseline_row.strip("|").split("|")]
    # The fixed chain is the right choice only for S03; nothing is proposed or reflected on.
    assert baseline_cells[1:3] == ["0.083", "0"]
    assert baseline_cells[5:] == ["0.000", "0.00"]

    agent_row = next(
        line for line in out.splitlines() if line.startswith("| Smart Recruitment Agent ")
    )
    agent_cells = [c.strip() for c in agent_row.strip("|").split("|")]
    assert agent_cells[1:3] == ["1.000", "0"]
    assert agent_cells[5] == "0.750"


def test_the_cli_replays_a_cached_run_without_calling_the_provider_again(
    provider: tuple[ScenarioFakeLlm, DomainFakeEmbedder], tmp_path: Path
) -> None:
    llm, embedder = provider
    cache = ["--cache", str(tmp_path / "cache")]

    experiment3_cli.main([str(SHIPPED), *cache])
    made = (len(llm.calls), embedder.calls)
    experiment3_cli.main([str(SHIPPED), *cache])

    assert made[0] > 0
    assert (len(llm.calls), embedder.calls) == made


def test_the_cli_needs_the_api_key_of_the_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(SystemExit, match="API key"):
        experiment3_cli.main([str(SHIPPED)])


def test_the_cli_refuses_real_cvs_on_gemini_without_the_owners_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    datasets = SHIPPED.parent.parent / "datasets"
    dataset_raw: dict[str, Any] = json.loads((datasets / "scratch-v1.json").read_text("utf-8"))
    dataset_raw["jobs"][0]["cvs"][0]["source"] = "real"
    (tmp_path / "datasets").mkdir()
    (tmp_path / "scenarios").mkdir()
    (tmp_path / "datasets" / "scratch-v1.json").write_text(json.dumps(dataset_raw), "utf-8")
    copy = tmp_path / "scenarios" / SHIPPED.name
    copy.write_text(SHIPPED.read_text("utf-8"), encoding="utf-8")
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "test")

    with pytest.raises(SystemExit, match="real"):
        experiment3_cli.main([str(copy)])
