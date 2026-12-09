"""Print the Experiment 3 comparison table for Baseline (fixed) vs Smart Recruitment Agent:
python -m smart_ats_eval.experiment3_cli SCENARIOS [--cache DIR]."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from smart_ats_eval import dataset, experiment3, scenarios
from smart_ats_eval.agent_runner import SmartRecruitmentAgent
from smart_ats_eval.cache import provider_clients
from smart_ats_eval.fixed_baseline import FixedBaseline
from smart_ats_scoring.embedding import embedder_from_env
from smart_ats_scoring.llm import has_llm_key, llm_from_env


def runners(cache: Path | None = None) -> list[experiment3.CampaignRunner]:
    """Every runner compared on each run: fixed Baseline and Smart Recruitment Agent.

    With `cache`, every provider call is replayed from that directory when an earlier
    invocation made it, as in Experiment 1.
    """
    extraction, reasoning, embedder, _, _ = provider_clients(
        cache, make_llm=llm_from_env, make_embedder=embedder_from_env
    )
    return [
        FixedBaseline(extraction, reasoning, embedder),
        SmartRecruitmentAgent(extraction, reasoning, embedder),
    ]


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m smart_ats_eval.experiment3_cli")
    parser.add_argument("scenarios", type=Path, help="scenarios JSON file")
    parser.add_argument(
        "--cache",
        type=Path,
        help="directory that saves every provider call, so a stopped run carries on later;"
        " it holds CV text, so keep it out of the repo",
    )
    args = parser.parse_args(argv)
    found = scenarios.load(args.scenarios)
    dataset.refuse_unconsented_free_tier(found.dataset)
    if not has_llm_key():
        sys.exit("The fixed Baseline calls the provider: it needs the API key of LLM_PROVIDER.")
    print(experiment3.compare(found, runners(args.cache)))


if __name__ == "__main__":
    main()
