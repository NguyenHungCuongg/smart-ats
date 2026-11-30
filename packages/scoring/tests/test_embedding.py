"""The Embedder seam: provider choice and refusal from the environment, the client stubbed."""

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from smart_ats_scoring import embedding, parsing, pricing
from smart_ats_scoring.embedding import (
    DIMENSIONS,
    EmbeddingResult,
    GeminiEmbedder,
    OpenAiEmbedder,
    TextEmbedding,
    cv_embedding_text,
    embed_text,
    embedder_from_env,
    job_embedding_text,
)
from smart_ats_scoring.llm import GEMINI_MAX_RETRIES, Usage


def _stub(embedder: Any, response: SimpleNamespace, sent: dict[str, Any]) -> None:
    def create(**kwargs: Any) -> SimpleNamespace:
        sent.update(kwargs)
        return response

    embedder.client = SimpleNamespace(embeddings=SimpleNamespace(create=create))


def _data(*vectors: list[float]) -> list[SimpleNamespace]:
    # index=None as Gemini's endpoint sends it: input order alone ties a vector to its string.
    return [SimpleNamespace(index=None, embedding=v) for v in vectors]


@pytest.fixture
def calibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        pricing.PRICES, "test-embedding", pricing.Price(Decimal("1"), Decimal("1"), Decimal(0))
    )
    monkeypatch.setitem(embedding.THRESHOLDS, "test-embedding", 0.8)


@pytest.mark.usefixtures("calibrated")
def test_a_gemini_key_alone_does_not_select_the_gemini_embedder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "g-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    assert isinstance(embedder_from_env("test-embedding"), OpenAiEmbedder)


@pytest.mark.usefixtures("calibrated")
def test_the_gemini_embedder_runs_only_when_the_provider_flag_asks_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "g-test")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    assert isinstance(embedder_from_env("test-embedding"), GeminiEmbedder)


def test_openai_returns_a_vector_per_string_in_order_with_its_usage() -> None:
    embedder = OpenAiEmbedder.__new__(OpenAiEmbedder)
    embedder.model = "text-embedding-test"
    sent: dict[str, Any] = {}
    response = SimpleNamespace(
        model="text-embedding-test",
        data=_data([1.0, 0.0], [0.0, 1.0]),
        usage=SimpleNamespace(prompt_tokens=7),
    )
    _stub(embedder, response, sent)

    result = embedder.embed(["REST API", "RESTful services"])

    assert sent == {
        "model": "text-embedding-test",
        "input": ["REST API", "RESTful services"],
        "dimensions": 1536,
    }
    assert result.vectors == [[1.0, 0.0], [0.0, 1.0]]
    assert result.usage == Usage("text-embedding-test", 7, 0, 0)


def test_gemini_bills_zero_tokens_since_its_endpoint_reports_no_usage() -> None:
    embedder = GeminiEmbedder.__new__(GeminiEmbedder)
    embedder.model = "gemini-embedding-test"
    sent: dict[str, Any] = {}
    _stub(
        embedder,
        SimpleNamespace(model="gemini-embedding-test", data=_data([1.0], [0.5]), usage=None),
        sent,
    )

    result = embedder.embed(["Java", "JavaScript"])

    # Gemini Embedding 2 takes its task in the text; THRESHOLDS is calibrated with it.
    assert sent["input"] == [
        "task: sentence similarity | query: Java",
        "task: sentence similarity | query: JavaScript",
    ]
    assert sent["dimensions"] == 1536
    assert result.vectors == [[1.0], [0.5]]
    assert result.usage == Usage("gemini-embedding-test", 0, 0, 0)


def test_a_reply_with_fewer_vectors_than_strings_is_an_error() -> None:
    # The native Gemini Embedding 2 API aggregates a list into one vector.
    embedder = GeminiEmbedder.__new__(GeminiEmbedder)
    embedder.model = "gemini-embedding-test"
    _stub(
        embedder, SimpleNamespace(model="gemini-embedding-test", data=_data([1.0]), usage=None), {}
    )

    with pytest.raises(RuntimeError, match="1 vectors for 2 strings"):
        embedder.embed(["Java", "JavaScript"])


def test_a_model_without_a_threshold_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        pricing.PRICES, "uncalibrated", pricing.Price(Decimal(1), Decimal(1), Decimal(0))
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    with pytest.raises(LookupError, match="no similarity threshold for model uncalibrated"):
        embedder_from_env("uncalibrated")


def test_a_model_without_a_price_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(embedding.THRESHOLDS, "unpriced", 0.8)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    with pytest.raises(LookupError, match="no price for model unpriced"):
        embedder_from_env("unpriced")


@pytest.mark.usefixtures("calibrated")
def test_a_dated_snapshot_takes_its_models_threshold() -> None:
    assert embedding.threshold("test-embedding-2026-08-01") == 0.8
    assert embedding.threshold("test-embedding-large") is None


@pytest.mark.usefixtures("calibrated")
def test_embedder_from_env_preserves_defaults_and_accepts_max_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("GEMINI_API_KEY", "g-test")

    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    assert embedder_from_env("test-embedding").client.max_retries == 2  # type: ignore[attr-defined]
    assert (
        embedder_from_env("test-embedding", max_retries=0).client.max_retries  # type: ignore[attr-defined]
        == 0
    )

    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    assert (
        embedder_from_env("test-embedding").client.max_retries  # type: ignore[attr-defined]
        == GEMINI_MAX_RETRIES
    )
    assert (
        embedder_from_env("test-embedding", max_retries=0).client.max_retries  # type: ignore[attr-defined]
        == 0
    )


def test_job_embedding_text_includes_structured_criteria_fields() -> None:
    text = job_embedding_text(
        {
            "title": "Senior Backend Engineer",
            "level": "SENIOR",
            "skills": [
                {"name": "Python", "must_have": True},
                {"name": "PostgreSQL", "must_have": True},
                {"name": "Docker", "must_have": False},
            ],
            "min_years_experience": 3.5,
            "education": "Đại học CNTT",
            "responsibilities": ["Thiết kế API", "Tối ưu truy vấn SQL"],
        }
    )

    assert "Senior Backend Engineer" in text
    assert "SENIOR" in text
    assert "Must-have skills: Python, PostgreSQL" in text
    assert "Nice-to-have skills: Docker" in text
    assert "3.5" in text
    assert "Đại học CNTT" in text
    assert "Thiết kế API" in text
    assert "Tối ưu truy vấn SQL" in text


def test_job_embedding_text_preserves_zero_years_and_skips_empty_fields() -> None:
    text = job_embedding_text(
        {
            "title": "Backend Intern",
            "level": "INTERN",
            "skills": [],
            "min_years_experience": 0,
            "education": None,
            "responsibilities": ["", "   "],
        }
    )

    assert "Backend Intern" in text
    assert "INTERN" in text
    assert "Minimum years of experience: 0" in text
    assert "Must-have" not in text
    assert "Education" not in text
    assert "Responsibilities" not in text
    assert job_embedding_text({}) == ""


def test_cv_embedding_text_excludes_all_pii_from_blind_and_raw_profiles() -> None:
    raw_profile = {
        "contact": {
            "full_name": "Nguyễn Thị Minh Châu",
            "email": "chau.nguyen@example.com",
            "phone": "0909876543",
            "links": ["https://github.com/minhchau", "https://linkedin.com/in/minhchau"],
        },
        "work_history": [
            {
                "company": "VietTech",
                "title": "Backend Developer",
                "start": "03/2021",
                "end": "nay",
                "responsibilities": ["Xây dựng dịch vụ FastAPI"],
                "achievements": [
                    (
                        "Nguyễn Thị Minh Châu đạt giải nhân viên xuất sắc; "
                        "liên hệ chau.nguyen@example.com"
                    ),
                    "Mã nguồn tại https://github.com/minhchau, hotline 0909876543",
                ],
            }
        ],
        "skills": {
            "hard": ["Python", "PostgreSQL"],
            "soft": ["Giao tiếp"],
            "tools": ["Docker", "Redis"],
            "languages": ["English"],
        },
        "education": [
            {
                "institution": "ĐH CNTT",
                "degree": "Cử nhân Khoa học Máy tính",
                "start": "2017",
                "end": "2021",
            }
        ],
        "certifications": ["AWS Solutions Architect"],
        "anomalies": ["Khoảng trống 2020"],
    }

    for candidate_profile in (raw_profile, parsing.blind_profile(raw_profile)):
        text = cv_embedding_text(candidate_profile)
        assert "Backend Developer" in text
        assert "VietTech" in text
        assert "Xây dựng dịch vụ FastAPI" in text
        assert "Python, PostgreSQL" in text
        assert "Giao tiếp" in text
        assert "Docker, Redis" in text
        assert "English" in text
        assert "Cử nhân Khoa học Máy tính" in text
        assert "ĐH CNTT" in text
        assert "AWS Solutions Architect" in text
        # FR-C2.4: no contact or identity details leak into the embedded text.
        for secret in (
            "Nguyễn Thị Minh Châu",
            "chau.nguyen@example.com",
            "0909876543",
            "https://github.com/minhchau",
            "https://linkedin.com/in/minhchau",
        ):
            assert secret not in text


def test_embed_text_returns_1536_dim_vector_and_usage() -> None:
    vec = [0.001 * i for i in range(DIMENSIONS)]

    class FakeEmbedder:
        model = "test-embedding"

        def embed(self, texts: list[str]) -> EmbeddingResult:
            assert texts == ["Title: Backend Engineer"]
            return EmbeddingResult([vec], Usage(self.model, 12, 0, 0))

    result = embed_text("Title: Backend Engineer", FakeEmbedder())

    assert result == TextEmbedding(vector=vec, usage=Usage("test-embedding", 12, 0, 0))
    assert len(result.vector) == DIMENSIONS


def test_embed_text_rejects_empty_text_or_wrong_dimensions() -> None:
    class WrongDimEmbedder:
        model = "test-embedding"

        def embed(self, texts: list[str]) -> EmbeddingResult:
            return EmbeddingResult([[1.0, 0.0]], Usage(self.model, 2, 0, 0))

    with pytest.raises(ValueError, match="empty"):
        embed_text("   ", WrongDimEmbedder())

    with pytest.raises(RuntimeError, match="expected 1536"):
        embed_text("Backend", WrongDimEmbedder())
