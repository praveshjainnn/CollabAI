import sys
from types import SimpleNamespace

import httpx
import pytest

from app.core.deps import get_current_user
from app.models.models import User
from app.routers import ai
from main import app


@pytest.fixture
def authenticated_user(monkeypatch):
    async def override_current_user():
        return User(
            id="ai-test-user",
            email="ai-test@example.com",
            name="AI Test User",
            password="not-used",
        )

    monkeypatch.setitem(app.dependency_overrides, get_current_user, override_current_user)


class ErrorResponse:
    status_code = 429
    is_error = True

    @property
    def text(self):
        raise AssertionError("Provider response body must not be read")


class TimeoutClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, *args, **kwargs):
        raise httpx.ReadTimeout("provider-key-must-not-be-logged")


class UpstreamErrorClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, *args, **kwargs):
        return ErrorResponse()


class SuccessfulGeminiModel:
    def __init__(self, model_name):
        self.model_name = model_name

    async def generate_content_async(self, *args, **kwargs):
        return SimpleNamespace(text="Gemini fallback result")


async def test_ai_command_reports_missing_provider_configuration(
    client, authenticated_user, monkeypatch
):
    monkeypatch.setattr(ai.settings, "GROQ_API_KEY", "")
    monkeypatch.setattr(ai.settings, "GEMINI_API_KEY", "")

    response = await client.post("/api/ai/command", json={"instruction": "Summarize"})

    assert response.status_code == 503
    assert response.json() == {
        "error": "The AI assistant is not configured. Please contact your administrator."
    }


async def test_ai_command_returns_safe_timeout_message_and_log(
    client, authenticated_user, monkeypatch, caplog
):
    monkeypatch.setattr(ai.settings, "GROQ_API_KEY", "provider-key-must-not-be-logged")
    monkeypatch.setattr(ai.settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(ai.httpx, "AsyncClient", lambda **kwargs: TimeoutClient())

    with caplog.at_level("WARNING", logger=ai.__name__):
        response = await client.post("/api/ai/command", json={"instruction": "Summarize"})

    assert response.status_code == 504
    assert response.json() == {
        "error": "The AI assistant took too long to respond. Please try again."
    }
    assert "provider=groq" in caplog.text
    assert "failure_type=ReadTimeout" in caplog.text
    assert "provider-key-must-not-be-logged" not in caplog.text
    assert "provider-key-must-not-be-logged" not in response.text


async def test_ai_command_hides_upstream_failure_details(
    client, authenticated_user, monkeypatch, caplog
):
    monkeypatch.setattr(ai.settings, "GROQ_API_KEY", "configured-key")
    monkeypatch.setattr(ai.settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(ai.httpx, "AsyncClient", lambda **kwargs: UpstreamErrorClient())

    with caplog.at_level("WARNING", logger=ai.__name__):
        response = await client.post("/api/ai/command", json={"instruction": "Summarize"})

    assert response.status_code == 502
    assert response.json() == {
        "error": "The AI assistant is temporarily unavailable. Please try again later."
    }
    assert "provider_status=429" in caplog.text
    assert "Provider response body must not be read" not in caplog.text


async def test_ai_command_falls_back_to_gemini_after_groq_failure(
    client, authenticated_user, monkeypatch
):
    monkeypatch.setattr(ai.settings, "GROQ_API_KEY", "configured-groq-key")
    monkeypatch.setattr(ai.settings, "GEMINI_API_KEY", "configured-gemini-key")
    monkeypatch.setattr(ai.httpx, "AsyncClient", lambda **kwargs: TimeoutClient())
    monkeypatch.setitem(
        sys.modules,
        "google.generativeai",
        SimpleNamespace(
            configure=lambda **kwargs: None,
            types=SimpleNamespace(GenerationConfig=lambda **kwargs: kwargs),
            GenerativeModel=SuccessfulGeminiModel,
        ),
    )

    response = await client.post("/api/ai/command", json={"instruction": "Summarize"})

    assert response.status_code == 200
    assert response.json()["output"] == "Gemini fallback result"
