import pytest
from pydantic import ValidationError

from src.config import AppConfig, ConfigManager, IMAEnvironmentConfig


def test_required_auth_and_knowledge_base_validate(monkeypatch):
    monkeypatch.setenv("IMA_X_IMA_COOKIE", "test-cookie")
    monkeypatch.setenv("IMA_X_IMA_BKN", "test-bkn")
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_ID", "kb-test")
    manager = ConfigManager()

    valid, error = manager.validate_config()

    assert valid is True
    assert error is None
    assert manager.get_config().knowledge_base_ids == ["kb-test"]


def test_multiple_knowledge_bases_are_deduplicated(monkeypatch):
    monkeypatch.setenv("IMA_X_IMA_COOKIE", "test-cookie")
    monkeypatch.setenv("IMA_X_IMA_BKN", "test-bkn")
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_IDS", "kb-a, kb-b, kb-a")
    manager = ConfigManager()

    assert manager.get_config().knowledge_base_id == "kb-a"
    assert manager.get_config().knowledge_base_ids == ["kb-a", "kb-b"]


def test_raw_response_logging_is_opt_in(monkeypatch):
    monkeypatch.delenv("IMA_ENABLE_RAW_LOGGING", raising=False)
    assert ConfigManager().app_config.enable_raw_logging is False

    monkeypatch.setenv("IMA_ENABLE_RAW_LOGGING", "true")
    assert ConfigManager().app_config.enable_raw_logging is True


def test_ask_queue_limit_default_and_environment_override(monkeypatch):
    monkeypatch.setitem(AppConfig.model_config, "env_file", None)
    monkeypatch.setitem(IMAEnvironmentConfig.model_config, "env_file", None)
    monkeypatch.delenv("IMA_ASK_QUEUE_LIMIT", raising=False)
    assert AppConfig().ask_queue_limit == 8

    monkeypatch.setenv("IMA_ASK_QUEUE_LIMIT", "0")
    monkeypatch.setenv("IMA_X_IMA_COOKIE", "test-cookie")
    monkeypatch.setenv("IMA_X_IMA_BKN", "test-bkn")
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_ID", "kb-test")
    assert ConfigManager().get_config().ask_queue_limit == 0


@pytest.mark.parametrize("value", ["-1", "invalid", "1.5", ""])
def test_invalid_ask_queue_limit_reports_config_error(monkeypatch, value):
    monkeypatch.setenv("IMA_ASK_QUEUE_LIMIT", value)
    with pytest.raises(ValidationError, match="ask_queue_limit"):
        AppConfig(_env_file=None)
