from __future__ import annotations

import argparse
import importlib
import json
import os
import platform
import shutil
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from . import __version__
from .engine import DEFAULT_WORKERS
from .entities import AnonError
from .providers import make_provider
from .runner import DEFAULT_MAX_FILE_MB, run
from .startup import load_environment, prepare_run
from .state import State
from .structured import SOURCES

PROVIDERS = ("openai", "anthropic", "codex", "claude", "rules")
DEFAULT_OUTPUT = Path("output")


def parser():
    root = argparse.ArgumentParser(
        prog="corpdata-simple-anon", description="Preliminary anonymization before anon_pipeline"
    )
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)
    start = commands.add_parser("run", help="Process a directory, ZIP/TAR archive or document")
    start.add_argument("input", type=Path, nargs="?", help="Export path; prompted when omitted in a terminal")
    start.add_argument(
        "--output", "-o", type=Path, default=DEFAULT_OUTPUT,
        help="Output directory for full and share ZIPs; default: %(default)s",
    )
    start.add_argument(
        "--state", type=Path, default=Path("state/company"),
        help="Shared company mapping, automatically reused between runs; default: %(default)s",
    )
    start.add_argument(
        "--provider", choices=PROVIDERS,
        help="Connection; prompted in a terminal, otherwise defaults to codex",
    )
    start.add_argument("--model", default="", help="Override the provider's default model or *_MODEL environment variable")
    start.add_argument(
        "--tenant", type=Path, help="Import salt/mint_version from the main pipeline tenant.yaml"
    )
    start.add_argument("--aliases", type=Path, help="Private JSON containing verified name aliases")
    start.add_argument("--namespace", default="default", help="Persistent namespace for a set of service instances")
    start.add_argument(
        "--source",
        choices=sorted(SOURCES),
        default="generic",
        help="Service for an archive without a service directory",
    )
    start.add_argument(
        "--chunk-chars", type=int, default=6000, help="LLM request size, 1000-24000 characters"
    )
    start.add_argument("--timeout", type=int, default=180, help="Timeout per request/process, in seconds")
    start.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                       help="Maximum simultaneous model requests; default: %(default)s")
    start.add_argument(
        "--max-file-mb", type=int, default=DEFAULT_MAX_FILE_MB,
        help="Optional per-file size limit in MiB; default: 0 (unlimited). Parser and record limits still apply",
    )
    start.add_argument(
        "--review-passes", type=int, choices=(0, 1, 2), default=1,
        help="Additional LLM review passes; default: 1",
    )
    init = commands.add_parser("init", help="Create private company state")
    init.add_argument("--state", type=Path, required=True)
    init.add_argument("--tenant", type=Path)
    score = commands.add_parser("evaluate", help="Measure missed and incorrect replacements on annotated JSONL")
    score.add_argument("dataset", type=Path)
    score.add_argument(
        "--output", "-o", type=Path, default=DEFAULT_OUTPUT / "evaluation.json",
        help="Report file; default: %(default)s",
    )
    score.add_argument("--provider", choices=PROVIDERS, default="rules")
    score.add_argument("--model", default="")
    score.add_argument("--timeout", type=int, default=180)
    score.add_argument("--chunk-chars", type=int, default=6000)
    score.add_argument("--review-passes", type=int, choices=(0, 1, 2), default=1)
    commands.add_parser("doctor", help="Check the environment without model requests")
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        load_environment()
        if args.command == "doctor":
            try:
                importlib.import_module("pymupdf")

                pdf = True
            except ImportError:
                pdf = False
            print(
                json.dumps(
                    {
                        "python": platform.python_version(),
                        "platform": platform.system(),
                        "architecture": platform.machine(),
                        "cpu_cores": os.cpu_count(),
                        "codex_installed": bool(shutil.which("codex")),
                        "claude_installed": bool(shutil.which("claude")),
                        "openai_key_configured": bool(os.environ.get("OPENAI_API_KEY")),
                        "anthropic_key_configured": bool(os.environ.get("ANTHROPIC_API_KEY")),
                        "pdf_support": pdf,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if args.command == "init":
            with State(args.state, args.tenant) as state:
                print(f"State initialized. fingerprint={state.fingerprint}, mint_version={state.version}")
            return 0
        if args.command == "evaluate":
            from .evaluation import evaluate

            if args.timeout < 1:
                raise AnonError("--timeout must be greater than zero")
            report = evaluate(
                args.dataset, args.output, make_provider(args.provider, args.model, args.timeout),
                review_passes=args.review_passes, chunk_chars=args.chunk_chars,
            )
            total = report["total"]
            print(f"Cases evaluated: {report['cases']}; TP={total['tp']}, FP={total['fp']}, FN={total['fn']}.")
            print("Report: " + str(args.output.resolve()))
            return 0
        if not 1000 <= args.chunk_chars <= 24000 or args.timeout < 1 or args.max_file_mb < 0:
            raise AnonError("Check --chunk-chars (1000-24000), --timeout and --max-file-mb (>=0)")
        if not args.namespace.strip():
            raise AnonError("--namespace must not be empty")
        if args.workers < 1:
            raise AnonError("--workers must be a positive integer")
        prepare_run(args)
        terminal, diagnostics = sys.stdout, sys.stderr

        def progress(message):
            if message.startswith("Error: "):
                print("Error: processing failed. See result/report.json in the private archive.", file=diagnostics)
            else:
                print(message, file=terminal, flush=True)

        with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
            provider = make_provider(args.provider, args.model, args.timeout)
            manifest = run(
                args.input,
                args.output,
                args.state,
                provider,
                tenant=args.tenant,
                aliases=args.aliases,
                namespace=args.namespace,
                source=args.source,
                chunk_chars=args.chunk_chars,
                workers=args.workers,
                max_file_mb=args.max_file_mb,
                review_passes=args.review_passes,
                progress=progress,
            )
        print(
            f"Status: {manifest['status']}; processed {manifest['files_processed']}/{manifest['files_total']}; "
            f"attachments kept unchanged: {manifest.get('files_skipped', 0)}."
        )
        for field, label in (("share_archive", "Share"), ("full_archive", "Full (private)")):
            if manifest.get(field):
                print(f"{label}: {args.output.resolve() / manifest[field]}")
        return {"complete": 0, "partial": 3, "failed": 1}[manifest["status"]]
    except (AnonError, OSError) as exc:
        print("Error: " + (str(exc) if isinstance(exc, AnonError) else type(exc).__name__), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted. Retry with the same --state to reuse saved progress.", file=sys.stderr)
        return 130
    except EOFError:
        print("Input closed. Run again in a terminal or provide the missing settings.", file=sys.stderr)
        return 2
