from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

from .entities import AnonError
from .providers import subscription_environment

CONNECTIONS = (
    ("codex", "ChatGPT subscription (Codex CLI)"),
    ("claude", "Claude subscription (Claude CLI)"),
    ("openai", "OpenAI API key"),
    ("anthropic", "Anthropic API key"),
)


def load_environment():
    try:
        load_dotenv(Path.cwd() / ".env", override=False, interpolate=False, encoding="utf-8-sig")
    except UnicodeError:
        raise AnonError("Could not read .env as UTF-8") from None


def prompt_input() -> Path:
    while True:
        value = input("Export path: ").strip()
        if not value:
            print("Enter a path to an export file or directory.")
            continue
        unquoted = value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value
        path = Path(unquoted).expanduser()
        if os.name != "nt" and not path.exists():
            try:
                parts = shlex.split(value)
            except ValueError:
                parts = []
            if len(parts) == 1:
                path = Path(parts[0]).expanduser()
        if path.is_symlink():
            print("Symbolic links are not supported. Enter the original path.")
        elif path.is_file() or path.is_dir():
            return path
        else:
            print("Path not found. Enter an existing file or directory.")


def prompt_provider() -> str:
    print("Connection:")
    for number, (_, label) in enumerate(CONNECTIONS, 1):
        print(f"  {number}. {label}")
    while True:
        value = input("Choose 1-4 [1]: ").strip().lower() or "1"
        for number, (provider, _) in enumerate(CONNECTIONS, 1):
            if value in {str(number), provider}:
                return provider
        print("Choose a number from 1 to 4.")


def prepare_api(provider: str, interactive: bool):
    variable = f"{provider.upper()}_API_KEY"
    if os.environ.get(variable, "").strip():
        return
    if not interactive:
        raise AnonError(f"Add {variable} to .env or run in a terminal to enter the key")
    label = "OpenAI" if provider == "openai" else "Anthropic"
    while True:
        key = input(f"{label} API key (visible): ").strip()
        if key:
            os.environ[variable] = key
            print("API key set for this run.")
            return
        print("Enter a non-empty API key.")


def subscription_signed_in(provider: str, executable: str, environment: dict[str, str]) -> bool:
    command = [executable, "login", "status"] if provider == "codex" else [
        executable, "auth", "status", "--json",
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, env=environment, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise AnonError(f"Could not check {provider} sign-in; retry or update its CLI") from None
    if result.returncode:
        return False
    if provider == "codex":
        return "chatgpt" in (result.stdout + result.stderr).lower()
    try:
        status = json.loads(result.stdout)
    except ValueError:
        raise AnonError("Could not read Claude sign-in status; update Claude CLI") from None
    if not isinstance(status, dict):
        raise AnonError("Could not read Claude sign-in status; update Claude CLI")
    return status.get("loggedIn") is True and status.get("authMethod") in ("claude.ai", "oauth_token")


def prepare_subscription(provider: str):
    executable = shutil.which(provider)
    if not executable:
        raise AnonError(f"Install {provider} CLI, then retry make run or choose an API key connection")
    environment = subscription_environment()
    if subscription_signed_in(provider, executable, environment):
        print(f"Using existing {provider} authorization.")
        return
    print(f"Opening {provider} sign-in. Follow the instructions below.", flush=True)
    command = [executable, "login"] if provider == "codex" else [executable, "auth", "login", "--claudeai"]
    try:
        result = subprocess.run(command, env=environment, timeout=300, check=False)
    except subprocess.TimeoutExpired:
        raise AnonError(f"{provider} sign-in timed out; retry make run") from None
    except OSError:
        raise AnonError(f"Could not start {provider} sign-in") from None
    if result.returncode or not subscription_signed_in(provider, executable, environment):
        raise AnonError(f"{provider} subscription sign-in did not complete; retry make run")
    print(f"{provider.capitalize()} authorization ready.")


def prepare_run(args):
    interactive = sys.stdin.isatty()
    if args.input is None:
        if not interactive:
            raise AnonError("Input is required; run in a terminal or use make run IN=/path/to/export.zip")
        args.input = prompt_input()
    args.input = args.input.expanduser()
    if not args.input.exists():
        raise AnonError("Input file or directory was not found")
    if args.input.is_symlink():
        raise AnonError("Input must not be a symbolic link")
    if args.provider is None:
        args.provider = prompt_provider() if interactive else "codex"
    if args.provider in {"openai", "anthropic"}:
        prepare_api(args.provider, interactive)
    elif interactive and args.provider in {"codex", "claude"}:
        prepare_subscription(args.provider)
