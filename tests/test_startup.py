import json
import os
import select
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from corpdata_simple_anon import cli, startup
from corpdata_simple_anon.entities import AnonError


@pytest.fixture(autouse=True)
def isolated_startup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", dict(os.environ))
    for key in (
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_MODEL", "ANTHROPIC_MODEL",
        "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)


def completed_run(received):
    def run(input_path, output, state, provider, **kwargs):
        received.update(input=input_path, output=output, state=state, provider=provider)
        kwargs["progress"]("Indexing export.")
        print("synthetic library warning", file=sys.stderr)
        return {"status": "complete", "files_processed": 1, "files_total": 1}
    return run


@pytest.mark.parametrize("provider,choice", [("openai", "3"), ("anthropic", "4")])
def test_bare_run_prompts_for_export_connection_and_visible_key(tmp_path, monkeypatch, capsys, provider, choice):
    source = tmp_path / "sample export.zip"
    source.write_bytes(b"test input")
    answers = iter([str(source), choice, "", "  synthetic-key  "])
    prompts, received = [], {}

    def answer(prompt):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setattr(cli, "run", completed_run(received))
    assert cli.main(["run"]) == 0
    assert received["input"] == source
    assert received["output"] == Path("output")
    assert received["state"] == Path("state/company")
    assert received["provider"].provider == provider
    assert received["provider"].key == "synthetic-key"
    assert received["provider"].model == {"openai": "gpt-6.1-sol", "anthropic": "claude-opus-5-5"}[provider]
    assert prompts[0] == "Export path: "
    assert "Choose 1-4" in prompts[1]
    assert all("API key (visible)" in prompt for prompt in prompts[2:])
    assert list(tmp_path.iterdir()) == [source]
    assert "synthetic-key" not in capsys.readouterr().out


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_dotenv_is_loaded_automatically_with_environment_precedence(tmp_path, monkeypatch, provider, capsys):
    prefix = provider.upper()
    source = tmp_path / "sample.txt"
    source.write_text("Synthetic text", encoding="utf-8")
    (tmp_path / ".env").write_text(
        f"export {prefix}_API_KEY='file-key'\n{prefix}_MODEL=file-model\n", encoding="utf-8",
    )
    monkeypatch.setenv(f"{prefix}_API_KEY", "environment-key")
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("Configured values must not prompt"))
    received = {}
    monkeypatch.setattr(cli, "run", completed_run(received))
    assert cli.main(["run", str(source), "--provider", provider]) == 0
    assert received["provider"].key == "environment-key"
    assert received["provider"].model == "file-model"
    console = capsys.readouterr()
    assert console.err == ""
    assert "Indexing export." in console.out and "Status: complete;" in console.out


def test_partial_run_keeps_exit_code_without_success_message(tmp_path, capsys):
    source = tmp_path / "sample.txt"
    source.write_text("Synthetic text", encoding="utf-8")
    assert cli.main(["run", str(source), "--provider", "rules"]) == 3
    console = capsys.readouterr()
    assert console.err == "" and "Status: partial;" in console.out
    with zipfile.ZipFile(tmp_path / "output/sample_full.zip") as archive:
        assert json.loads(archive.read("result/local_manifest.json"))["status"] == "partial"


def test_failed_run_keeps_error_in_private_report(tmp_path, monkeypatch, capsys, provider):
    source = tmp_path / "sample.txt"
    source.write_text("Synthetic text", encoding="utf-8")

    def fail(*args, **kwargs):
        raise AnonError("synthetic-private-error")

    monkeypatch.setattr(provider, "extract", fail)
    monkeypatch.setattr(cli, "make_provider", lambda *_: provider)
    assert cli.main(["run", str(source), "--provider", "rules"]) == 1
    console = capsys.readouterr()
    assert "result/report.json" in console.err and "Status: failed;" in console.out
    assert "synthetic-private-error" not in console.out + console.err
    assert "Share: " not in console.out and "sample_full.zip" in console.out
    assert not (tmp_path / "output/sample_share.zip").exists()
    with zipfile.ZipFile(tmp_path / "output/sample_full.zip") as archive:
        assert "synthetic-private-error" in json.loads(archive.read("result/report.json"))["error"]


def test_dotenv_values_are_literal_and_example_is_not_loaded(tmp_path):
    (tmp_path / ".env.example").write_text("OPENAI_API_KEY=example-key\n", encoding="utf-8")
    startup.load_environment()
    assert "OPENAI_API_KEY" not in os.environ
    (tmp_path / ".env").write_text(
        'OPENAI_API_KEY="${UNSET_VAR}$(touch unexpected)"\n', encoding="utf-8",
    )
    startup.load_environment()
    assert os.environ["OPENAI_API_KEY"] == "${UNSET_VAR}$(touch unexpected)"
    assert not (tmp_path / "unexpected").exists()


@pytest.mark.parametrize("quoted", [False, True])
def test_export_path_accepts_spaces_and_retries_invalid_paths(tmp_path, monkeypatch, quoted):
    source = tmp_path / "sample export.zip"
    source.write_bytes(b"test input")
    path = f'"{source}"' if quoted else str(source)
    answers = iter(["", str(tmp_path / "missing.zip"), path])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert startup.prompt_input() == source


@pytest.mark.skipif(os.name == "nt", reason="POSIX terminal drag-and-drop paths")
def test_export_path_accepts_terminal_escaped_spaces(tmp_path, monkeypatch):
    source = tmp_path / "sample export.zip"
    source.write_bytes(b"test input")
    monkeypatch.setattr("builtins.input", lambda _: str(source).replace(" ", "\\ "))
    assert startup.prompt_input() == source


@pytest.mark.parametrize("choice,expected", [("", "codex"), ("2", "claude"), ("OpenAI", "openai")])
def test_provider_choice_retries_and_accepts_default_or_name(monkeypatch, choice, expected):
    answers = iter(["unknown", choice])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert startup.prompt_provider() == expected


def auth_result(command, provider, mode):
    if mode == "none":
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="synthetic-private-error")
    if provider == "codex":
        text = "Logged in using ChatGPT" if mode == "subscription" else "Logged in using an API key"
        return subprocess.CompletedProcess(command, 0, stdout="", stderr=text)
    status = {"loggedIn": True, "authMethod": "claude.ai" if mode == "subscription" else "api_key"}
    return subprocess.CompletedProcess(command, 0, stdout=json.dumps(status), stderr="")


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("initial", ["subscription", "none", "api"])
def test_subscription_reuses_login_or_opens_it_and_verifies_again(monkeypatch, capsys, provider, initial):
    monkeypatch.setattr(shutil, "which", lambda _: f"/test/{provider}")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-anthropic-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.test")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "synthetic-subscription-token")
    commands, statuses = [], []

    def run(command, **kwargs):
        commands.append(command)
        environment = kwargs["env"]
        assert not {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
                    "CLAUDE_CODE_USE_BEDROCK", "CLAUDECODE"} & environment.keys()
        assert environment["CLAUDE_CODE_OAUTH_TOKEN"] == "synthetic-subscription-token"
        if "status" in command:
            mode = initial if not statuses else "subscription"
            statuses.append(mode)
            return auth_result(command, provider, mode)
        assert "capture_output" not in kwargs
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    startup.prepare_subscription(provider)
    if initial == "subscription":
        assert len(commands) == 1
    else:
        assert len(commands) == 3
        assert commands[1] == ([f"/test/{provider}", "login"] if provider == "codex" else [
            f"/test/{provider}", "auth", "login", "--claudeai",
        ])
        assert statuses == [initial, "subscription"]
    console = capsys.readouterr()
    assert console.err == ""
    expected = "" if initial == "subscription" else f"Opening {provider} sign-in. Follow the instructions below.\n"
    assert console.out == expected


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_failed_sign_in_stops_before_provider_or_processing(tmp_path, monkeypatch, capsys, provider):
    source = tmp_path / "sample.txt"
    source.write_text("Synthetic text", encoding="utf-8")
    monkeypatch.setattr(shutil, "which", lambda _: f"/test/{provider}")
    monkeypatch.setattr(subprocess, "run", lambda command, **_: auth_result(command, provider, "none"))
    monkeypatch.setattr(cli, "make_provider", lambda *_: pytest.fail("No model provider after failed sign-in"))
    monkeypatch.setattr(cli, "run", lambda *_: pytest.fail("No processing after failed sign-in"))
    assert cli.main(["run", str(source), "--provider", provider]) == 2
    assert not (tmp_path / "state").exists()
    assert not (tmp_path / "output").exists()
    console = capsys.readouterr()
    assert "sign-in did not complete" in console.err
    assert "synthetic-private-error" not in console.out + console.err


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_missing_cli_has_actionable_error(monkeypatch, provider):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(AnonError, match=f"Install {provider} CLI"):
        startup.prepare_subscription(provider)


@pytest.mark.parametrize("failure", ["timeout", "invalid-json"])
def test_status_failure_does_not_open_login_or_expose_raw_output(monkeypatch, failure):
    def run(command, **_):
        assert "status" in command
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 15, output="synthetic-private-error")
        return subprocess.CompletedProcess(command, 0, stdout="synthetic-private-error", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(AnonError) as caught:
        startup.subscription_signed_in("claude", "/test/claude", {})
    assert "synthetic-private-error" not in str(caught.value)


@pytest.mark.parametrize("missing", ["input", "key"])
def test_noninteractive_run_fails_without_prompting(tmp_path, monkeypatch, capsys, missing):
    source = tmp_path / "sample.txt"
    source.write_text("Synthetic text", encoding="utf-8")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("Do not prompt without a terminal"))
    monkeypatch.setattr(cli, "make_provider", lambda *_: pytest.fail("Do not create a provider without settings"))
    args = ["run"] if missing == "input" else ["run", str(source), "--provider", "openai"]
    assert cli.main(args) == 2
    assert ("Input is required" if missing == "input" else "OPENAI_API_KEY") in capsys.readouterr().err


@pytest.mark.parametrize("exception,exit_code", [(EOFError, 2), (KeyboardInterrupt, 130)])
def test_prompt_cancellation_does_not_start_processing(tmp_path, monkeypatch, capsys, exception, exit_code):
    def cancel(_):
        raise exception

    monkeypatch.setattr("builtins.input", cancel)
    monkeypatch.setattr(cli, "make_provider", lambda *_: pytest.fail("Do not start after cancelled input"))
    assert cli.main(["run"]) == exit_code
    assert not (tmp_path / "output").exists()
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt" or not shutil.which("make"), reason="POSIX make argument forwarding")
@pytest.mark.parametrize("explicit", [False, True])
def test_make_run_forwards_only_supplied_input_and_provider(tmp_path, explicit):
    project = Path(__file__).resolve().parents[1]
    stub = tmp_path / "inspect_args.py"
    stub.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    stub.chmod(0o700)
    command = [
        "make", "--no-print-directory", "-f", str(project / "Makefile"), "run",
        f"RUN_PYTHON={stub}",
        "IN=", "PROVIDER=", "SOURCE=generic", "STATE=state/company", "OUT=output", "MODEL=",
    ]
    if explicit:
        command.extend(["IN=/test/export with spaces.zip", "PROVIDER=openai", "MODEL=explicit-model"])
    result = subprocess.run(command, capture_output=True, text=True, env=dict(os.environ), timeout=15, check=True)
    arguments = json.loads(result.stdout)
    assert arguments[:3] == ["-m", "corpdata_simple_anon", "run"]
    assert "--state" in arguments and "--output" in arguments
    if explicit:
        assert arguments[3] == "/test/export with spaces.zip"
        assert arguments[arguments.index("--provider") + 1] == "openai"
        assert arguments[arguments.index("--model") + 1] == "explicit-model"
    else:
        assert arguments[3] == "--source"
        assert "--provider" not in arguments and "--model" not in arguments


@pytest.mark.skipif(os.name == "nt" or not shutil.which("make"), reason="POSIX terminal integration")
def test_make_run_interactive_terminal_echo_and_synthetic_packages(tmp_path):
    import pty

    project = Path(__file__).resolve().parents[1]
    source = tmp_path / "sample.txt"
    source.write_text("Contact demo@example.test", encoding="utf-8")
    output = tmp_path / "output"
    wrapper = tmp_path / "offline_python.py"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from corpdata_simple_anon import cli\n"
        "from corpdata_simple_anon.providers import APIProvider\n"
        "os.environ.pop('OPENAI_API_KEY', None)\n"
        "cli.load_environment = lambda: None\n"
        "APIProvider.extract = lambda self, text, **kwargs: {'entities': []}\n"
        "raise SystemExit(cli.main(sys.argv[3:]))\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    command = [
        "make", "--no-print-directory", "run", f"RUN_PYTHON={wrapper}",
        "IN=", "PROVIDER=", "MODEL=", f"STATE={tmp_path / 'state'}", f"OUT={output}",
    ]
    master, slave = pty.openpty()
    process = subprocess.Popen(
        command, cwd=project, stdin=slave, stdout=slave, stderr=slave, env=dict(os.environ),
    )
    os.close(slave)
    transcript = bytearray()
    steps = [
        (b"Export path:", str(source).encode()),
        (b"Choose 1-4", b"3"),
        (b"API key (visible):", b"synthetic-visible-key"),
    ]
    sent = 0
    deadline = time.monotonic() + 15
    try:
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    block = os.read(master, 65536)
                except OSError:
                    break
                if not block:
                    break
                transcript.extend(block)
                if sent < len(steps) and steps[sent][0] in transcript:
                    os.write(master, steps[sent][1] + b"\n")
                    sent += 1
            elif process.poll() is not None:
                break
        process.wait(timeout=2)
    finally:
        os.close(master)
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)
    console = transcript.decode("utf-8")
    assert process.returncode == 0, console
    assert sent == len(steps)
    assert "OpenAI API key (visible): synthetic-visible-key" in console
    assert "Status: complete;" in console
    assert f"Share: {output}/sample_share.zip" in console
    assert f"Full (private): {output}/sample_full.zip" in console
    assert sorted(path.name for path in output.iterdir()) == ["sample_full.zip", "sample_share.zip"]
    with zipfile.ZipFile(output / "sample_share.zip") as share:
        assert sorted(share.namelist()) == ["entity_map.jsonl", "sample_anonymized.zip"]
