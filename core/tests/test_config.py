import pytest
from promptbook_copilot.config import (
    DEFAULT_CONTEXT_RATIO,
    DEFAULT_CONTEXT_WINDOW_TOKENS,
    Config,
)


def test_context_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROMPTBOOK_COPILOT_CONTEXT_TOKENS", raising=False)
    monkeypatch.delenv("PROMPTBOOK_COPILOT_CONTEXT_WINDOW_TOKENS", raising=False)

    config = Config.from_env()
    assert config.context_window_tokens == DEFAULT_CONTEXT_WINDOW_TOKENS == 128_000
    assert config.context_tokens == round(DEFAULT_CONTEXT_RATIO * 128_000) == 89_600


def test_context_tokens_reads_absolute_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TOKENS", "64000")

    assert Config.from_env().context_tokens == 64_000


def test_context_tokens_fraction_is_of_context_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TOKENS", "0.70")

    assert Config.from_env().context_tokens == 89_600


def test_context_tokens_fraction_uses_custom_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_WINDOW_TOKENS", "200000")
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TOKENS", "0.5")

    assert Config.from_env().context_tokens == 100_000


def test_context_tokens_one_is_full_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TOKENS", "1")

    assert Config.from_env().context_tokens == DEFAULT_CONTEXT_WINDOW_TOKENS


def test_context_tokens_invalid_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TOKENS", "abc")

    assert Config.from_env().context_tokens == round(DEFAULT_CONTEXT_RATIO * 128_000)


def test_context_tokens_non_integer_above_one_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TOKENS", "1.5")

    assert Config.from_env().context_tokens == round(DEFAULT_CONTEXT_RATIO * 128_000)


def test_context_tokens_zero_or_negative_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TOKENS", "0")
    assert Config.from_env().context_tokens == round(DEFAULT_CONTEXT_RATIO * 128_000)

    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TOKENS", "-5")
    assert Config.from_env().context_tokens == round(DEFAULT_CONTEXT_RATIO * 128_000)


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
def test_context_tokens_non_finite_falls_back(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TOKENS", raw)

    assert Config.from_env().context_tokens == round(DEFAULT_CONTEXT_RATIO * 128_000)


def test_context_target_tokens_default_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROMPTBOOK_COPILOT_CONTEXT_TARGET_TOKENS", raising=False)

    assert Config.from_env().context_target_tokens == 0


def test_context_target_tokens_fraction_and_absolute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TARGET_TOKENS", "0.25")
    assert Config.from_env().context_target_tokens == 32_000

    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TARGET_TOKENS", "12000")
    assert Config.from_env().context_target_tokens == 12_000


def test_context_target_tokens_invalid_falls_back_to_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for raw in ("0", "-5", "abc", "1.5", "nan", "inf"):
        monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_TARGET_TOKENS", raw)
        assert Config.from_env().context_target_tokens == 0


@pytest.mark.parametrize("raw", ["0", "-1000", "abc"])
def test_context_window_non_positive_falls_back(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("PROMPTBOOK_COPILOT_CONTEXT_WINDOW_TOKENS", raw)

    config = Config.from_env()
    assert config.context_window_tokens == DEFAULT_CONTEXT_WINDOW_TOKENS
    assert config.context_tokens == round(DEFAULT_CONTEXT_RATIO * 128_000)
