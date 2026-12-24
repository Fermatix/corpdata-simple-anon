from __future__ import annotations

import argparse
import io
import json
import os
import platform
import resource
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from bundles import open_data, read_artifact

PROJECT = Path(__file__).resolve().parents[2]
ROOT = PROJECT / "tests" / "artifacts" / "streaming"
MIB = 1024**2
PROFILES = [
    {"id": "synthetic-user-01", "fullName": "Иван Петров", "email": "ivan.petrov@example.test"},
    {"id": "synthetic-user-02", "fullName": "Анна Соколова", "email": "anna.sokolova@example.test"},
    {"id": "synthetic-user-03", "fullName": "Олег Смирнов", "email": "oleg.smirnov@example.test"},
]
PHONE = "+7 (999) 123-45-67"
INN = "7707083893"
OGRN = "1027700132195"
SENTENCE = (
    "The import worker processes a batch and records the result. "
    "Progress is written after each batch, and retry resumes at the saved cursor. "
)
BODY = (SENTENCE * (65536 // len(SENTENCE) + 1))[:65536]


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def generate(case, target_mib):
    source = case / "input" / "youtrack"
    source.mkdir(parents=True)
    users = source / "users.jsonl"
    with users.open("w", encoding="utf-8") as stream:
        for profile in PROFILES:
            stream.write(json.dumps(profile, ensure_ascii=False) + "\n")
    issues = source / "issues.jsonl"
    total, records = 0, 0
    with issues.open("wb") as stream:
        while total < target_mib * MIB:
            profile = PROFILES[records % len(PROFILES)]
            row = {
                "id": f"synthetic-issue-{records:08d}",
                "idReadable": f"SYN-{records:08d}",
                "summary": f"Synthetic task: {profile['fullName']}",
                "description": (
                    f"Contact {profile['fullName']} via {profile['email']}. "
                    f"Телефон: {PHONE}; ИНН: {INN}; ОГРН: {OGRN}. " + BODY
                ),
                "reporterId": profile["id"],
                "reporter": profile,
            }
            encoded = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
            stream.write(encoded)
            total += len(encoded)
            records += 1
    archive_path = case / "export.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(users, "youtrack/users.jsonl")
        archive.write(issues, "youtrack/issues.jsonl")
    return {"issues_bytes": total, "issues_mib": total / MIB, "records": records,
            "archive_bytes": archive_path.stat().st_size}


def worker(case):
    started = time.monotonic()
    from corpdata_simple_anon.cli import main

    code = main([
        "run", str(case / "export.zip"), "--output", str(case / "output"),
        "--state", str(case / "state"), "--provider", "rules", "--source", "youtrack",
    ])
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    write_json(case / "metrics.json", {
        "exit_code": code, "elapsed_seconds": time.monotonic() - started,
        "peak_rss_bytes": peak if sys.platform == "darwin" else peak * 1024,
        "python": platform.python_version(), "platform": platform.platform(),
    })
    return code


def verify(case, expected):
    output = case / "output"
    manifest = json.loads(read_artifact(output, "local_manifest.json"))
    assert manifest["max_file_mb"] == 0, manifest
    assert manifest["status"] == "partial", manifest
    assert manifest["files_processed"] == 2 and manifest["files_excluded"] == 0, manifest
    assert manifest["llm_requests"] == 0 and not manifest["llm_used"], manifest
    with open_data(output) as archive:
        assert set(archive.namelist()) == {"youtrack/users.jsonl", "youtrack/issues.jsonl"}
        with archive.open("youtrack/users.jsonl") as member:
            users = [json.loads(line) for line in io.TextIOWrapper(member, encoding="utf-8")]
        assert len(users) == len(PROFILES)
        for original, cleaned in zip(PROFILES, users, strict=True):
            assert original["id"] != cleaned["id"]
            assert original["fullName"] != cleaned["fullName"]
            assert cleaned["email"] == "EMAIL_REDACTED"
        count = 0
        with archive.open("youtrack/issues.jsonl") as member:
            for index, line in enumerate(io.TextIOWrapper(member, encoding="utf-8")):
                row = json.loads(line)
                person = users[index % len(users)]
                assert row["id"] == f"synthetic-issue-{index:08d}"
                assert row["idReadable"] == f"SYN-{index:08d}"
                assert row["reporterId"] == person["id"] == row["reporter"]["id"]
                assert row["reporter"]["fullName"] == person["fullName"]
                assert row["summary"] == f"Synthetic task: {person['fullName']}"
                assert row["description"].endswith(BODY)
                assert all(token in row["description"] for token in (
                    person["fullName"], "EMAIL_REDACTED", "PHONE_REDACTED",
                    "INN_REDACTED", "OGRN_REDACTED",
                ))
                assert all(value not in line for value in (
                    PHONE, INN, OGRN, *(value for profile in PROFILES for value in profile.values()),
                ))
                count += 1
        assert count == expected["records"], (count, expected["records"])
    return {"records_verified": count, "task_ids_preserved": True,
            "user_links_preserved": True, "known_pii_removed": True,
            "ordinary_text_preserved": True, "manifest": manifest}


def main():
    parser = argparse.ArgumentParser(description="Benchmark streaming JSONL anonymization with synthetic data")
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--case", default="large")
    parser.add_argument("--target-mib", type=int, default=384)
    args = parser.parse_args()
    if args.worker:
        return worker(args.worker)
    if args.target_mib < 1 or args.case not in {"small", "large"}:
        parser.error("Use a positive size and case small or large")
    case = ROOT / args.case
    case.mkdir(parents=True)
    expected = generate(case, args.target_mib)
    print(json.dumps({"generated": expected}), flush=True)
    env = dict(os.environ, PYTHONPATH=str(PROJECT / "src"), PYTHONDONTWRITEBYTECODE="1")
    with (case / "run.log").open("w", encoding="utf-8") as log:
        result = subprocess.run(
            [sys.executable, "-u", str(Path(__file__).resolve()), "--worker", str(case)],
            env=env, stdout=log, stderr=subprocess.STDOUT, check=False,
        )
    assert result.returncode == 3, result.returncode
    checks = verify(case, expected)
    metrics = json.loads((case / "metrics.json").read_text(encoding="utf-8"))
    summary = {"synthetic_only": True, "provider": "rules", "input": expected,
               "metrics": metrics, "checks": checks}
    write_json(case / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
