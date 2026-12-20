from app.config import Settings
from app.services import llm_service


class FakeLLM:
    provider = "fake"

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.model = kwargs["model"]


def test_get_llm_explicitly_passes_project_llm_settings(monkeypatch) -> None:
    settings = Settings(
        _env_file=None,
        llm_model_id="planner-model",
        llm_api_key="planner-secret",
        llm_base_url="https://llm.example/v1",
        llm_timeout=91,
        openai_api_key="legacy-secret",
        openai_model="legacy-model",
    )
    monkeypatch.setattr(llm_service, "get_settings", lambda: settings)
    monkeypatch.setattr(llm_service, "HelloAgentsLLM", FakeLLM)
    llm_service.reset_llm()

    result = llm_service.get_llm()

    assert result.kwargs == {
        "model": "planner-model",
        "api_key": "planner-secret",
        "base_url": "https://llm.example/v1",
        "timeout": 91,
    }
    assert llm_service.get_llm() is result
    llm_service.reset_llm()


def test_get_llm_falls_back_to_legacy_openai_settings(monkeypatch) -> None:
    settings = Settings(
        _env_file=None,
        llm_model_id="",
        llm_api_key="",
        llm_base_url="",
        openai_api_key="legacy-secret",
        openai_base_url="https://legacy.example/v1",
        openai_model="legacy-model",
    )
    monkeypatch.setattr(llm_service, "get_settings", lambda: settings)
    monkeypatch.setattr(llm_service, "HelloAgentsLLM", FakeLLM)
    llm_service.reset_llm()

    result = llm_service.get_llm()

    assert result.kwargs["model"] == "legacy-model"
    assert result.kwargs["api_key"] == "legacy-secret"
    assert result.kwargs["base_url"] == "https://legacy.example/v1"
    llm_service.reset_llm()
