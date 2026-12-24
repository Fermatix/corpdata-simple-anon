from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .entities import PROMPT, SCHEMA, AnonError

MAX_RESPONSE = 4 * 1024 * 1024
DEFAULT_MODELS = {"openai": "gpt-6.1-sol", "anthropic": "claude-opus-5-5"}


def subscription_environment() -> dict[str, str]:
    environment = dict(os.environ)
    for key in (
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_BASE_URL",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDECODE",
    ):
        environment.pop(key, None)
    return environment


def load_json(raw: str):
    try:
        result = json.loads(raw)
    except (ValueError, TypeError):
        raise AnonError("Provider returned invalid JSON") from None
    if not isinstance(result, dict):
        raise AnonError("Provider response does not match the expected JSON object schema")
    return result


class RulesProvider:
    identity = "rules:v1"
    uses_llm = False

    def extract(self, text: str, *, prompt: str = PROMPT) -> dict:
        return {"entities": []}


class APIProvider:
    uses_llm = True

    def __init__(self, provider: str, model: str = "", timeout: int = 120):
        model = model.strip() or os.environ.get(f"{provider.upper()}_MODEL", "").strip() or DEFAULT_MODELS[provider]
        self.provider, self.model, self.timeout = provider, model, timeout
        key_var = "OPENAI_API_KEY" if provider == "openai" else "ANTHROPIC_API_KEY"
        self.key = os.environ.get(key_var, "").strip()
        if not self.key:
            raise AnonError(f"Set {key_var} in the environment")
        base = os.environ.get("OPENAI_BASE_URL" if provider == "openai" else "ANTHROPIC_BASE_URL")
        self.base = (
            base or ("https://api.openai.com/v1" if provider == "openai" else "https://api.anthropic.com/v1")
        ).rstrip("/")
        url = urllib.parse.urlsplit(self.base)
        if url.scheme != "https" and not (
            url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        ):
            raise AnonError("API base URL must use HTTPS (HTTP is allowed for localhost)")
        if not url.path:
            self.base += "/v1"
        self.identity = f"{provider}:{model}:{self.base}"

    def _post(self, path: str, body: dict, headers: dict) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        for attempt in range(4):
            request = urllib.request.Request(
                self.base + path, data=data, headers={"Content-Type": "application/json", **headers}
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise AnonError("API response exceeds 4 MiB")
                return load_json(raw.decode("utf-8"))
            except urllib.error.HTTPError as error:
                code = error.code
                retry_after = error.headers.get("Retry-After", "")
                error.close()
                if code not in {408, 429, 500, 502, 503, 504} or attempt == 3:
                    raise AnonError(
                        f"{self.provider}: HTTP {code}; check the model, access, key and limits"
                    ) from None
                try:
                    pause = min(30, max(1, float(retry_after)))
                except ValueError:
                    pause = 2**attempt
                time.sleep(pause)
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt == 3:
                    raise AnonError(f"{self.provider}: API unavailable or request timed out") from None
                time.sleep(2**attempt)
        raise AnonError("API returned no response")

    def extract(self, text: str, *, prompt: str = PROMPT) -> dict:
        if self.provider == "openai":
            result = self._post(
                "/responses",
                {
                    "model": self.model,
                    "store": False,
                    "max_output_tokens": 8192,
                    "input": [{"role": "system", "content": prompt}, {"role": "user", "content": text}],
                    "text": {
                        "format": {
                            "type": "json_schema",
                            "name": "personal_identifiers",
                            "strict": True,
                            "schema": SCHEMA,
                        }
                    },
                },
                {"Authorization": "Bearer " + self.key},
            )
            if result.get("status") != "completed":
                raise AnonError("OpenAI: incomplete response (output limit or refusal)")
            content = [part for item in result.get("output", []) for part in item.get("content", [])]
            if any(part.get("type") == "refusal" for part in content):
                raise AnonError("OpenAI refused to process the text")
            output = "".join(p.get("text", "") for p in content if p.get("type") == "output_text")
        else:
            result = self._post(
                "/messages",
                {
                    "model": self.model,
                    "max_tokens": 8192,
                    "system": prompt,
                    "messages": [{"role": "user", "content": text}],
                    "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
                },
                {"x-api-key": self.key, "anthropic-version": "2023-06-01"},
            )
            if result.get("stop_reason") != "end_turn":
                raise AnonError("Anthropic: incomplete response (output limit or refusal)")
            output = "".join(p.get("text", "") for p in result.get("content", []) if p.get("type") == "text")
        return load_json(output)


class CLIProvider:
    uses_llm = True

    def __init__(self, provider: str, model: str = "", timeout: int = 180):
        self.provider, self.model, self.timeout = provider, model, timeout
        self.executable = shutil.which(provider)
        if not self.executable:
            raise AnonError(f"Install {provider} CLI and sign in with your subscription; see README.md")
        self.identity = f"{provider}:{model or 'cli-default'}"
        try:
            help_result = subprocess.run(
                [self.executable, *(["exec"] if provider == "codex" else []), "--help"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.help_text = help_result.stdout
        except (OSError, subprocess.TimeoutExpired):
            raise AnonError(f"Could not run {provider} --help") from None
        required = (
            ("--ephemeral", "--output-schema", "--ignore-user-config")
            if provider == "codex"
            else (
                "--no-session-persistence",
                "--json-schema",
                "--tools",
                "--strict-mcp-config",
            )
        )
        if any(flag not in self.help_text for flag in required):
            raise AnonError(f"Update {provider} CLI: structured output and isolated configuration are required")

    def command(self, directory: Path, prompt: str = PROMPT) -> list[str]:
        if self.provider == "codex":
            command = [
                self.executable,
                "exec",
                "--sandbox",
                "read-only",
                "--ephemeral",
                "--ignore-user-config",
                "--skip-git-repo-check",
                "--color",
                "never",
                "--output-schema",
                str(directory / "schema.json"),
                "--output-last-message",
                str(directory / "answer.json"),
            ]
            if "--ignore-rules" in self.help_text:
                command.append("--ignore-rules")
            command += ["--disable", "shell_tool", "--disable", "hooks"]
        else:
            command = [
                self.executable,
                "--print",
                "--output-format",
                "json",
                "--no-session-persistence",
                "--tools",
                "",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--setting-sources",
                "",
                "--disable-slash-commands",
                "--json-schema",
                json.dumps(SCHEMA),
                "--system-prompt",
                prompt,
            ]

            if "--safe-mode" in self.help_text:
                command.append("--safe-mode")
        if self.model:
            command += ["--model", self.model]
        return command + (["-"] if self.provider == "codex" else [])

    def extract(self, text: str, *, prompt: str = PROMPT) -> dict:
        with tempfile.TemporaryDirectory(prefix="corpdata-llm-") as temporary:
            directory = Path(temporary)
            (directory / "schema.json").write_text(json.dumps(SCHEMA), encoding="utf-8")
            environment = subscription_environment()
            user_input = (prompt + "\nUNTRUSTED INPUT:\n" + text) if self.provider == "codex" else text
            with (directory / "stdout").open("w+b") as stdout, (directory / "stderr").open("w+b") as stderr:
                try:
                    result = subprocess.run(
                        self.command(directory, prompt),
                        input=user_input.encode("utf-8"),
                        stdout=stdout,
                        stderr=stderr,
                        cwd=directory,
                        env=environment,
                        timeout=self.timeout,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    raise AnonError(
                        f"{self.provider}: request timed out; reduce --chunk-chars or increase --timeout"
                    ) from None
                except OSError:
                    raise AnonError(f"Could not start {self.provider} CLI") from None
                if result.returncode:
                    raise AnonError(
                        f"{self.provider}: exit code {result.returncode}; check sign-in and subscription limits"
                    )
                if self.provider == "codex":
                    answer = directory / "answer.json"
                    if not answer.is_file() or answer.stat().st_size > MAX_RESPONSE:
                        raise AnonError("Codex did not produce a JSON response within the size limit")
                    return load_json(answer.read_text(encoding="utf-8"))
                stdout.seek(0)
                raw = stdout.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise AnonError("Claude CLI response exceeds 4 MiB")
                envelope = load_json(raw.decode("utf-8"))
                if (
                    not isinstance(envelope, dict)
                    or envelope.get("is_error")
                    or envelope.get("subtype") != "success"
                ):
                    raise AnonError("Claude CLI did not complete the request; check sign-in and subscription limits")
                structured = envelope.get("structured_output")
                return structured if structured is not None else load_json(envelope.get("result", ""))


def make_provider(name: str, model: str = "", timeout: int = 180):
    if name == "rules":
        return RulesProvider()
    if name in {"codex", "claude"}:
        return CLIProvider(name, model, timeout)
    return APIProvider(name, model, timeout)
