"""Unit tests for LLMClient HTTP calls, retry logic, and client injection using respx."""

import json
import httpx
import pytest
import respx

from src.core.llm_client import LLMClient


def _isolate_llm_env(monkeypatch, **active_keys):
    """Prevent .env or host environment variables from leaking into LLMClient tests."""
    monkeypatch.setenv("CHRONEXA_OFFLINE", "0")
    for var in (
        "GROQ_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "ANTHROPIC_MODEL",
    ):
        monkeypatch.setenv(var, "")
    for key, val in active_keys.items():
        monkeypatch.setenv(key, val)


def test_openai_success_parses_response_and_sends_expected_request(monkeypatch):
    _isolate_llm_env(
        monkeypatch,
        OPENAI_API_KEY="sk-test-openai-key",
        OPENAI_MODEL="gpt-4o-mini",
        OPENAI_BASE_URL="https://api.openai.com/v1",
    )

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"status": "ok"}'}}]},
            )
        )
        with httpx.Client() as injected_client:
            client = LLMClient(http_client=injected_client)
            assert client.provider == "openai"
            result = client.call_openai("You are helpful.", "Say ok.")

    assert result == '{"status": "ok"}'
    assert route.call_count == 1
    req = route.calls.last.request
    assert req.headers["authorization"] == "Bearer sk-test-openai-key"
    assert req.headers["content-type"] == "application/json"
    assert req.headers["user-agent"] == "Chronexa/2.0"

    payload = json.loads(req.read().decode("utf-8"))
    assert payload == {
        "model": "gpt-4o-mini",
        "messages": [
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "Say ok."},
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }


def test_openai_429_rate_limit_retries_with_retry_after(monkeypatch):
    _isolate_llm_env(
        monkeypatch,
        OPENAI_API_KEY="sk-test-openai-key",
        OPENAI_BASE_URL="https://api.openai.com/v1",
    )
    sleep_calls = []
    monkeypatch.setattr("src.core.llm_client.time.sleep", sleep_calls.append)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://api.openai.com/v1/chat/completions").mock(
            side_effect=[
                httpx.Response(
                    429,
                    headers={"Retry-After": "1"},
                    json={"error": {"message": "Rate limit exceeded"}},
                ),
                httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": '{"recovered": true}'}}]},
                ),
            ]
        )
        with httpx.Client() as injected_client:
            client = LLMClient(http_client=injected_client)
            result = client.call_openai("sys", "user", retries=2)

    assert result == '{"recovered": true}'
    assert route.call_count == 2
    assert sleep_calls == [1.5]


def test_openai_429_caps_large_retry_after_and_handles_non_numeric(monkeypatch):
    _isolate_llm_env(
        monkeypatch,
        OPENAI_API_KEY="sk-test-openai-key",
        OPENAI_BASE_URL="https://api.openai.com/v1",
    )
    sleep_calls = []
    monkeypatch.setattr("src.core.llm_client.time.sleep", sleep_calls.append)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://api.openai.com/v1/chat/completions").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "30"}),
                httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}),
                httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": '{"done": 1}'}}]},
                ),
            ]
        )
        with httpx.Client() as injected_client:
            client = LLMClient(http_client=injected_client)
            result = client.call_openai("sys", "user", retries=3)

    assert result == '{"done": 1}'
    assert route.call_count == 3
    # Attempt 0: min(3.0, 30.5) = 3.0; Attempt 1: non-numeric falls back to 2.0 * (1 + 1) = 4.0
    assert sleep_calls == [3.0, 4.0]


def test_openai_500_server_error_retries_then_raises(monkeypatch):
    _isolate_llm_env(
        monkeypatch,
        OPENAI_API_KEY="sk-test-openai-key",
        OPENAI_BASE_URL="https://api.openai.com/v1",
    )
    sleep_calls = []
    monkeypatch.setattr("src.core.llm_client.time.sleep", sleep_calls.append)

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://api.openai.com/v1/chat/completions").mock(
            return_value=httpx.Response(500, json={"error": "Internal server error"})
        )
        with httpx.Client() as injected_client:
            client = LLMClient(http_client=injected_client)
            with pytest.raises(RuntimeError, match="openai API HTTP 500 error"):
                client.call_openai("sys", "user", retries=2)

    assert route.call_count == 2
    assert sleep_calls == [2]


def test_anthropic_success_strips_fences_and_sends_expected_headers(monkeypatch):
    _isolate_llm_env(
        monkeypatch,
        ANTHROPIC_API_KEY="sk-ant-test-key",
        ANTHROPIC_MODEL="claude-3-5-haiku-20241022",
    )

    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(
                200,
                json={"content": [{"text": '```json\n{"answer": "anthropic"}\n```'}]},
            )
        )
        with httpx.Client() as injected_client:
            client = LLMClient(http_client=injected_client)
            assert client.provider == "anthropic"
            result = client.call_anthropic("System prompt", "User prompt")

    assert result == '{"answer": "anthropic"}'
    assert route.call_count == 1
    req = route.calls.last.request
    assert req.headers["x-api-key"] == "sk-ant-test-key"
    assert req.headers["anthropic-version"] == "2023-06-01"
    assert req.headers["content-type"] == "application/json"
    assert req.headers["user-agent"] == "Chronexa/2.0"

    payload = json.loads(req.read().decode("utf-8"))
    assert payload == {
        "model": "claude-3-5-haiku-20241022",
        "max_tokens": 1024,
        "system": "System prompt",
        "messages": [{"role": "user", "content": "User prompt"}],
        "temperature": 0.0,
    }


def test_anthropic_error_and_retry_behavior(monkeypatch):
    _isolate_llm_env(monkeypatch, ANTHROPIC_API_KEY="sk-ant-test-key")
    sleep_calls = []
    monkeypatch.setattr("src.core.llm_client.time.sleep", sleep_calls.append)

    # Single attempt fails immediately with RuntimeError
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(500, json={"error": "upstream error"})
        )
        with httpx.Client() as injected_client:
            client = LLMClient(http_client=injected_client)
            with pytest.raises(RuntimeError, match="Anthropic API call failed"):
                client.call_anthropic("sys", "user", retries=1)
        assert route.call_count == 1
        assert sleep_calls == []

    # With retries=2, retries after sleeping 2s and succeeds
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post("https://api.anthropic.com/v1/messages").mock(
            side_effect=[
                httpx.Response(503, json={"error": "overloaded"}),
                httpx.Response(200, json={"content": [{"text": '{"ok": true}'}]}),
            ]
        )
        with httpx.Client() as injected_client:
            client = LLMClient(http_client=injected_client)
            res = client.call_anthropic("sys", "user", retries=2)
        assert res == '{"ok": true}'
        assert route.call_count == 2
        assert sleep_calls == [2]


def test_injected_http_client_is_used_exclusively(monkeypatch):
    _isolate_llm_env(
        monkeypatch,
        OPENAI_API_KEY="sk-test-openai-key",
        OPENAI_BASE_URL="https://api.openai.com/v1",
    )

    seen_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"transport": "injected"}'}}]},
        )

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as custom_client:
        client = LLMClient(http_client=custom_client)
        res = client.call_openai("sys", "user")

    assert res == '{"transport": "injected"}'
    assert seen_urls == ["https://api.openai.com/v1/chat/completions"]
