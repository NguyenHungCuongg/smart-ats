"""The Embedder seam: one call that embeds a list of strings, plus the usage to bill."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from openai import OpenAI
from openai.types import CreateEmbeddingResponse

from smart_ats_scoring.llm import GEMINI_BASE_URL, GEMINI_MAX_RETRIES, Usage, llm_provider
from smart_ats_scoring.parsing import ANONYMOUS, blind_profile
from smart_ats_scoring.pricing import by_model, price

# ADR-0005: the vector(1536) columns, and an HNSW index caps at 2,000 dimensions.
DIMENSIONS = 1536

# Least cosine at which two skill names count as one skill, by model name matched like PRICES.
# Chosen from the labelled pairs in packages/scoring/tests/skill_pairs.json, which
# tests/test_embedding_live.py checks it against. When no value splits every pair, it sits
# above the highest different pair: a false match inflates Technical Fit, a missed one only
# falls back to v0. Changing a value bumps RUBRIC_VERSION (ADR-0006).
THRESHOLDS: dict[str, float] = {
    # 2026-11-01, with the similarity task prefix: just above the highest different pair, 0.9157
    # (Kiểm thử thủ công / Kiểm thử tự động); the five same pairs it misses are in MISSED of
    # test_embedding_live.py. Without the prefix the highest different pair is 0.8749 and 18 of
    # the 28 same pairs fall below it.
    "gemini-embedding-2": 0.92,
    # text-embedding-3-large: not calibrated yet (needs an OpenAI key, issue #107), so refused.
}


def threshold(model: str) -> float | None:
    return by_model(THRESHOLDS, model)


@dataclass(frozen=True)
class EmbeddingResult:
    vectors: list[list[float]]
    usage: Usage


@dataclass(frozen=True)
class TextEmbedding:
    """One 1536-dim embedding vector and its billed Usage for Talent Rediscovery (FR-A1.6)."""

    vector: list[float]
    usage: Usage


class Embedder(Protocol):
    model: str

    def embed(self, texts: list[str]) -> EmbeddingResult: ...


def _vectors(response: CreateEmbeddingResponse, texts: list[str]) -> list[list[float]]:
    if len(response.data) != len(texts):
        raise RuntimeError(
            f"{response.model} returned {len(response.data)} vectors for {len(texts)} strings"
        )
    # In input order; Gemini's endpoint leaves index None, so it cannot be sorted on.
    return [d.embedding for d in response.data]


class OpenAiEmbedder:
    def __init__(self, model: str, *, max_retries: int | None = None) -> None:
        self.model = model
        self.client = OpenAI() if max_retries is None else OpenAI(max_retries=max_retries)

    def embed(self, texts: list[str]) -> EmbeddingResult:
        response = self.client.embeddings.create(
            model=self.model, input=texts, dimensions=DIMENSIONS
        )
        return EmbeddingResult(
            _vectors(response, texts), Usage(response.model, response.usage.prompt_tokens, 0, 0)
        )


class GeminiEmbedder:
    """Gemini's OpenAI-compatible embeddings, for free testing with synthetic data (FR-C1.5)."""

    def __init__(self, model: str, api_key: str, *, max_retries: int | None = None) -> None:
        self.model = model
        retries = GEMINI_MAX_RETRIES if max_retries is None else max_retries
        self.client = OpenAI(api_key=api_key, base_url=GEMINI_BASE_URL, max_retries=retries)

    def embed(self, texts: list[str]) -> EmbeddingResult:
        # Gemini Embedding 2 has no task_type: the task goes in the text, and THRESHOLDS is
        # calibrated with it (without it the labelled pairs overlap far more).
        response = self.client.embeddings.create(
            model=self.model,
            input=[f"task: sentence similarity | query: {t}" for t in texts],
            dimensions=DIMENSIONS,
        )
        # ponytail: this endpoint returns usage=None, so the entry bills 0 tokens; exact while
        # the model is free, count tokens natively if a paid Gemini embedding model is added.
        return EmbeddingResult(_vectors(response, texts), Usage(response.model, 0, 0, 0))


def embedder_from_env(model: str, *, max_retries: int | None = None) -> Embedder:
    # Refused before any call: an unpriced model would spend tokens the ledger cannot record
    # (FR-C1.4), an uncalibrated one would match must-haves on a guessed threshold.
    if price(model) is None:
        raise LookupError(f"no price for model {model} in smart_ats_scoring.pricing.PRICES")
    if threshold(model) is None:
        raise LookupError(
            f"no similarity threshold for model {model} in smart_ats_scoring.embedding.THRESHOLDS"
        )
    if llm_provider() == "gemini":
        return GeminiEmbedder(model, os.environ["GEMINI_API_KEY"], max_retries=max_retries)
    return OpenAiEmbedder(model, max_retries=max_retries)


def _clean_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [cleaned for item in values if (cleaned := _clean_text(item))]


def job_embedding_text(criteria: Mapping[str, Any]) -> str:
    """Normalized text representation of a Job's confirmed criteria for 1536-dim embedding."""
    lines: list[str] = []
    if title := _clean_text(criteria.get("title")):
        lines.append(f"Title: {title}")
    if level := _clean_text(criteria.get("level")):
        lines.append(f"Level: {level}")

    raw_skills = criteria.get("skills")
    if isinstance(raw_skills, list):
        must_have = [
            name
            for skill in raw_skills
            if isinstance(skill, Mapping)
            and bool(skill.get("must_have"))
            and (name := _clean_text(skill.get("name")))
        ]
        nice_to_have = [
            name
            for skill in raw_skills
            if isinstance(skill, Mapping)
            and not bool(skill.get("must_have"))
            and (name := _clean_text(skill.get("name")))
        ]
        if must_have:
            lines.append(f"Must-have skills: {', '.join(must_have)}")
        if nice_to_have:
            lines.append(f"Nice-to-have skills: {', '.join(nice_to_have)}")

    min_years = criteria.get("min_years_experience")
    if isinstance(min_years, int | float) and not isinstance(min_years, bool):
        lines.append(f"Minimum years of experience: {min_years:g}")

    if education := _clean_text(criteria.get("education")):
        lines.append(f"Education: {education}")

    if responsibilities := _clean_list(criteria.get("responsibilities")):
        lines.append(f"Responsibilities: {'; '.join(responsibilities)}")

    return "\n".join(lines)


def _ensure_blind_profile(profile: Mapping[str, Any]) -> Mapping[str, Any]:
    contact = profile.get("contact")
    if isinstance(contact, Mapping):
        has_pii = bool(
            contact.get("email")
            or contact.get("phone")
            or contact.get("links")
            or ((name := _clean_text(contact.get("full_name"))) and name != ANONYMOUS)
        )
        if has_pii:
            normalized_contact = {
                "full_name": contact.get("full_name"),
                "email": contact.get("email"),
                "phone": contact.get("phone"),
                "links": list(contact.get("links") or []),
            }
            return blind_profile({**profile, "contact": normalized_contact})
    return profile


def cv_embedding_text(profile: Mapping[str, Any]) -> str:
    """Normalized text representation of a CV Document's Blind Profile for 1536-dim embedding.

    Strictly omits all contact and identity fields (FR-C2.4); if given a raw parsed_profile,
    scrubs PII via `blind_profile` first.
    """
    scrubbed = _ensure_blind_profile(profile)
    lines: list[str] = []

    work_history = scrubbed.get("work_history")
    if isinstance(work_history, list):
        entries: list[str] = []
        for entry in work_history:
            if not isinstance(entry, Mapping):
                continue
            header_parts = [
                part
                for part in (_clean_text(entry.get("title")), _clean_text(entry.get("company")))
                if part
            ]
            date_parts = [
                part
                for part in (_clean_text(entry.get("start")), _clean_text(entry.get("end")))
                if part
            ]
            segments: list[str] = []
            if header_parts:
                header = " at ".join(header_parts)
                if date_parts:
                    header = f"{header} ({' - '.join(date_parts)})"
                segments.append(header)
            elif date_parts:
                segments.append(" - ".join(date_parts))
            if resp := _clean_list(entry.get("responsibilities")):
                segments.append(f"Responsibilities: {'; '.join(resp)}")
            if ach := _clean_list(entry.get("achievements")):
                segments.append(f"Achievements: {'; '.join(ach)}")
            if segments:
                entries.append(" | ".join(segments))
        if entries:
            lines.append("Work history:\n" + "\n".join(f"- {e}" for e in entries))

    skills = scrubbed.get("skills")
    if isinstance(skills, Mapping):
        for key, label in (
            ("hard", "Hard skills"),
            ("soft", "Soft skills"),
            ("tools", "Tools"),
            ("languages", "Languages"),
        ):
            if items := _clean_list(skills.get(key)):
                lines.append(f"{label}: {', '.join(items)}")

    education = scrubbed.get("education")
    if isinstance(education, list):
        edu_entries: list[str] = []
        for entry in education:
            if not isinstance(entry, Mapping):
                continue
            parts = [
                part
                for part in (
                    _clean_text(entry.get("degree")),
                    _clean_text(entry.get("institution")),
                )
                if part
            ]
            date_parts = [
                part
                for part in (_clean_text(entry.get("start")), _clean_text(entry.get("end")))
                if part
            ]
            if parts:
                line = ", ".join(parts)
                if date_parts:
                    line = f"{line} ({' - '.join(date_parts)})"
                edu_entries.append(line)
        if edu_entries:
            lines.append(f"Education: {'; '.join(edu_entries)}")

    if certs := _clean_list(scrubbed.get("certifications")):
        lines.append(f"Certifications: {', '.join(certs)}")

    return "\n".join(lines)


def embed_text(text: str, embedder: Embedder) -> TextEmbedding:
    """Embed one normalized text into a 1536-dim vector and return its Usage for billing."""
    if not text.strip():
        raise ValueError("cannot embed empty text")
    result = embedder.embed([text])
    vector = result.vectors[0]
    if len(vector) != DIMENSIONS:
        raise RuntimeError(
            f"{embedder.model} returned {len(vector)} dimensions, expected {DIMENSIONS}"
        )
    return TextEmbedding(vector=vector, usage=result.usage)
