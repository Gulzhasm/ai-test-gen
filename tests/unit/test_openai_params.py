"""Tests for OpenAI request parameters per model family."""
from core.services.llm.openai_provider import completion_params, is_reasoning_model


def test_classic_models_keep_temperature_and_max_tokens():
    assert completion_params("gpt-4o", 0.2, 16000) == {"temperature": 0.2, "max_tokens": 16000}
    assert not is_reasoning_model("gpt-4o-mini")


def test_reasoning_models_use_completion_tokens_with_floor(monkeypatch):
    monkeypatch.delenv("OPENAI_MIN_OUTPUT_TOKENS", raising=False)
    monkeypatch.delenv("OPENAI_REASONING_EFFORT", raising=False)
    for model in ("gpt-6.1-sol", "gpt-5.5", "o3"):
        assert completion_params(model, 0.2, 150) == {"max_completion_tokens": 32000}
    assert completion_params("gpt-6.1-sol", 0.2, 64000) == {"max_completion_tokens": 64000}


def test_reasoning_effort_from_env(monkeypatch):
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "high")
    monkeypatch.setenv("OPENAI_MIN_OUTPUT_TOKENS", "20000")
    assert completion_params("gpt-6.1-sol", 0.2, 100) == {"max_completion_tokens": 20000, "reasoning_effort": "high"}
