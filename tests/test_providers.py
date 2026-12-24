import io
import json
import subprocess
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

from corpdata_simple_anon.entities import PROMPT, REVIEW_PROMPT, AnonError, validate_entities
from corpdata_simple_anon.providers import DEFAULT_MODELS, APIProvider, CLIProvider, make_provider

PAYLOAD = {"entities": [{"kind": "PERSON", "text": "John Smith", "canonical": "John Smith", "confidence": "high"}]}


@pytest.fixture(autouse=True)
def isolated_provider_environment(monkeypatch):
    for key in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "OPENAI_MODEL", "ANTHROPIC_MODEL"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("prompt", [PROMPT, REVIEW_PROMPT])
@pytest.mark.parametrize("model", ["", "test-model"])
def test_api_wire_contract(provider, prompt, model, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-secret")
    received = []

    def request(req, timeout):
        received.append((req, json.loads(req.data)))
        if provider == "openai":
            return io.BytesIO(
                json.dumps(
                    {
                        "status": "completed",
                        "output": [{"content": [{"type": "output_text", "text": json.dumps(PAYLOAD)}]}],
                    }
                ).encode()
            )
        return io.BytesIO(
            json.dumps(
                {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(PAYLOAD)}]}
            ).encode()
        )

    with patch("urllib.request.urlopen", side_effect=request):
        assert APIProvider(provider, model).extract("John Smith", prompt=prompt) == PAYLOAD
    req, body = received[0]
    assert body["model"] == (model or DEFAULT_MODELS[provider])
    if provider == "openai":
        assert req.full_url.endswith("/v1/responses")
        assert body["store"] is False
        assert body["text"]["format"]["strict"] is True
        assert body["input"][0]["content"] == prompt
    else:
        assert req.full_url.endswith("/v1/messages")
        assert body["output_config"]["format"]["type"] == "json_schema"
        assert body["system"] == prompt


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("factory", [APIProvider, make_provider])
@pytest.mark.parametrize(
    "explicit,configured,expected",
    [("", None, None), ("", "  ", None), ("", "env-model", "env-model"),
     ("explicit-model", "env-model", "explicit-model")],
)
def test_api_model_precedence(provider, factory, explicit, configured, expected, monkeypatch):
    monkeypatch.setenv(f"{provider.upper()}_API_KEY", "test-secret")
    if configured is not None:
        monkeypatch.setenv(f"{provider.upper()}_MODEL", configured)
    instance = factory(provider, explicit)
    assert instance.model == (expected or DEFAULT_MODELS[provider])
    assert instance.identity.startswith(f"{provider}:{instance.model}:")


def test_api_auth_error_does_not_expose_body_or_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    error = urllib.error.HTTPError(
        "https://api.openai.com/v1/responses", 401, "error", {}, io.BytesIO(b"private-document-and-secret")
    )
    with patch("urllib.request.urlopen", side_effect=error), pytest.raises(AnonError) as caught:
        APIProvider("openai", "test-model").extract("John Smith")
    assert "401" in str(caught.value)
    assert "private-document" not in str(caught.value)
    assert "test-secret" not in str(caught.value)


def test_retry_limit_and_refusal(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    calls = []

    def request(req, timeout):
        calls.append(req)
        if len(calls) < 3:
            raise urllib.error.HTTPError(req.full_url, 429, "rate limit", {"Retry-After": "0"}, io.BytesIO())
        return io.BytesIO(
            json.dumps({"status": "completed", "output": [{"content": [{"type": "refusal"}]}]}).encode()
        )

    with (
        patch("urllib.request.urlopen", side_effect=request),
        patch("time.sleep"),
        pytest.raises(AnonError, match="refused"),
    ):
        APIProvider("openai", "test-model").extract("John Smith")
    assert len(calls) == 3


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("prompt", [PROMPT, REVIEW_PROMPT])
def test_subscription_command_stdin_and_no_api_keys(provider, prompt, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-subscription")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-for-subscription")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription-token")
    monkeypatch.setattr("shutil.which", lambda name: "/bin/" + name)
    calls = []

    def run(command, **kwargs):
        if "--help" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="--ephemeral --output-schema --ignore-user-config --ignore-rules --no-session-persistence --json-schema --tools --strict-mcp-config --safe-mode",
            )
        calls.append((command, kwargs))
        assert b"John Smith" in kwargs["input"]
        assert "John Smith" not in " ".join(command)
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert "ANTHROPIC_API_KEY" not in kwargs["env"]
        assert kwargs["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "subscription-token"
        if provider == "codex":
            assert prompt.encode() in kwargs["input"]
            assert "read-only" in command
            assert "shell_tool" in command
            assert "hooks" in command
            Path(command[command.index("--output-last-message") + 1]).write_text(json.dumps(PAYLOAD))
        else:
            assert command[command.index("--system-prompt") + 1] == prompt
            assert command[command.index("--tools") + 1] == ""
            assert "--bare" not in command
            kwargs["stdout"].write(
                json.dumps({"subtype": "success", "is_error": False, "structured_output": PAYLOAD}).encode()
            )
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert CLIProvider(provider).extract("John Smith", prompt=prompt) == PAYLOAD
    assert len(calls) == 1
    assert not Path(calls[0][1]["cwd"]).exists()


def test_skips_invented_names_but_rejects_bad_schema():
    invented = {"kind": "PERSON", "text": "Invented", "canonical": "Name", "confidence": "high"}
    actual = {"kind": "PERSON", "text": "John Smith", "canonical": "John Smith", "confidence": "high"}
    [mention] = validate_entities({"entities": [invented, actual]}, "John Smith")
    assert mention.text == "John Smith" and not mention.uncertain
    with pytest.raises(AnonError):
        validate_entities({"entities": "not-a-list"}, "John Smith")


def test_custom_api_endpoint_requires_https(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://remote.example/v1")
    with pytest.raises(AnonError, match="HTTPS"):
        APIProvider("openai", "test-model")
