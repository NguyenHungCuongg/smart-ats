"""Print the Experiment 1 comparison table: python -m smart_ats_eval DATASET [--split] [--runs]."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from smart_ats_eval import dataset, harness
from smart_ats_eval.baseline import Bm25Baseline
from smart_ats_eval.cache import provider_clients
from smart_ats_eval.config_a import ConfigA
from smart_ats_eval.config_b import ConfigB
from smart_ats_eval.config_d import ConfigD, Parser
from smart_ats_scoring.llm import has_llm_key


def configs(cache: Path | None = None) -> list[harness.Config]:
    """Every Config compared on each run. A new one only needs adding here.

    With `cache`, every provider call is replayed from that directory when an earlier
    invocation made it, so a run stopped by a daily limit carries on another day.
    """
    found: list[harness.Config] = [Bm25Baseline()]
    if has_llm_key():
        extraction, reasoning, embedder, extraction_model, model = provider_clients(cache)
        # One parse per document for every Config, so they differ only in how they score.
        parser = Parser(extraction)
        found += [
            ConfigA(embedder),
            ConfigB(parser, reasoning, model),
            ConfigD(parser, reasoning, model, embedder, "Config C", must_have_coverage=False),
            ConfigD(parser, reasoning, model, embedder),
            ConfigD(parser, extraction, extraction_model, embedder, "Config D-luna"),
        ]
    else:
        print("Configs A-D skipped: they need the API key of LLM_PROVIDER.", file=sys.stderr)
    return found


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m smart_ats_eval")
    parser.add_argument("dataset", type=Path, help="dataset JSON file")
    parser.add_argument("--split", choices=dataset.SPLITS, default="dev")
    parser.add_argument(
        "--runs", type=int, default=1, help="runs per Config; stability needs 2 or more"
    )
    parser.add_argument(
        "--cache",
        type=Path,
        help="directory that saves every provider call, so a stopped run carries on later;"
        " it holds CV text, so keep it out of the repo",
    )
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    data = dataset.load(args.dataset)
    dataset.refuse_unconsented_free_tier(data)
    print(harness.compare(data, configs(args.cache), args.split, args.runs))


if __name__ == "__main__":
    main()
