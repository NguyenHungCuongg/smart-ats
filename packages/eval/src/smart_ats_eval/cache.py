"""Replays provider calls from disk (`--cache DIR`), so a run cut short by a free tier's daily
limit carries on another day without paying for the calls it already made.

A call is keyed by its model, its full request and how many times this invocation has made
that request before: run 2 of `--runs 2` asks again instead of replaying run 1, which would
fake a perfect Stability, and the next invocation replays both runs in order.
The directory holds CV text the provider returned, so keep it out of the repo.
"""

import hashlib
import json
import os
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from smart_ats_scoring.embedding import Embedder, EmbeddingResult, embedder_from_env
from smart_ats_scoring.llm import Llm, LlmResult, Usage, llm_from_env
from smart_ats_scoring.pricing import price


class _Store:
    def __init__(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        self.seen: Counter[str] = Counter()

    def path(self, request: dict[str, Any]) -> Path:
        body = json.dumps(request, ensure_ascii=False, sort_keys=True)
        self.seen[body] += 1
        key = hashlib.sha256(f"{self.seen[body]}\n{body}".encode()).hexdigest()
        return self.directory / f"{key}.json"

    def write(self, path: Path, value: dict[str, Any]) -> None:
        # Whole or not at all: a run killed mid-write must not leave a file it cannot read.
        partial = path.with_suffix(".partial")
        partial.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        os.replace(partial, path)


class CachedLlm:
    def __init__(self, llm: Llm, directory: Path, model: str) -> None:
        """`model` is the one `llm` calls: Config D and D-luna send the same prompt to two."""
        self.llm = llm
        self.store = _Store(directory)
        self.model = model

    def structured(
        self,
        system: str,
        user: str,
        name: str,
        schema: dict[str, Any],
        temperature: float | None = None,
    ) -> LlmResult:
        path = self.store.path(
            {
                "model": self.model,
                "system": system,
                "user": user,
                "name": name,
                "schema": schema,
                "temperature": temperature,
            }
        )
        if path.exists():
            saved = json.loads(path.read_text(encoding="utf-8"))
            return LlmResult(saved["data"], Usage(**saved["usage"]))
        result = self.llm.structured(system, user, name, schema, temperature)
        self.store.write(path, {"data": result.data, "usage": asdict(result.usage)})
        return result


class CachedEmbedder:
    def __init__(self, embedder: Embedder, directory: Path) -> None:
        self.embedder = embedder
        self.store = _Store(directory)
        self.model = embedder.model

    def embed(self, texts: list[str]) -> EmbeddingResult:
        path = self.store.path({"model": self.model, "texts": texts})
        if path.exists():
            saved = json.loads(path.read_text(encoding="utf-8"))
            return EmbeddingResult(saved["vectors"], Usage(**saved["usage"]))
        result = self.embedder.embed(texts)
        self.store.write(path, {"vectors": result.vectors, "usage": asdict(result.usage)})
        return result


def provider_clients(
    cache: Path | None = None,
    *,
    make_llm: Callable[[str], Llm] = llm_from_env,
    make_embedder: Callable[[str], Embedder] = embedder_from_env,
) -> tuple[Llm, Llm, Embedder, str, str]:
    """Build `(extraction, reasoning, embedder, extraction_model, reasoning_model)` from env,
    failing before any provider call if a model lacks a price or similarity threshold."""
    model = os.environ["LLM_REASONING_MODEL"]
    extraction_model = os.environ["LLM_EXTRACTION_MODEL"]
    for name in (model, extraction_model):
        if price(name) is None:  # before any call, so no spend goes unpriced
            sys.exit(f"No price for model {name} in smart_ats_scoring.pricing.PRICES.")
    try:
        # Refuses a model with no price or no similarity threshold.
        embedder = make_embedder(os.environ["EMBEDDING_MODEL"])
    except LookupError as e:
        sys.exit(f"{e}.")
    extraction = make_llm(extraction_model)
    reasoning = make_llm(model)
    if cache:
        extraction = CachedLlm(extraction, cache, extraction_model)
        reasoning = CachedLlm(reasoning, cache, model)
        embedder = CachedEmbedder(embedder, cache)
    return extraction, reasoning, embedder, extraction_model, model
