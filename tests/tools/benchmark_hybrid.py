"""One synthetic YouTrack cold/warm pair; emit a single JSON line, without network calls.

PYTHONPATH=src:tests python tests/tools/benchmark_hybrid.py
Point the first PYTHONPATH entry at another checkout's src to compare revisions.
Only runner.run is timed. Leak counts are distinct exact values across all requests
or the entire public export; occurrences also count repeated exposures. Contextual
entities are expected in discovery requests, never in the published data.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import string
import tempfile
import time
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from tools.bundles import open_data, read_artifact
from tools.hybrid_sample import ATTACHMENT, MARKERS, PAYLOAD, RecordingProvider, sample

from corpdata_simple_anon import runner

ISSUES = 2000
SEED = 38471
CONTEXTUAL = ("Анны Орловой", "КедрПлюс", "ВекторТест", "Сосновка")


def generate(root):
    rng = random.Random(SEED)
    source = root / "youtrack.zip"
    tokens, phones = [], []
    with ZipFile(sample(root / "initial.zip", ISSUES)) as original, ZipFile(source, "w") as archive:
        for name in original.namelist():
            data = original.read(name)
            if name == "issues.jsonl":
                rows = []
                for i, line in enumerate(data.splitlines()):
                    row = json.loads(line)
                    if i % 20 == 0:
                        tokens.append(
                            "glpat-" + "".join(rng.choices(string.ascii_letters + string.digits, k=20))
                        )
                        row["summary"] += "; CI " + tokens[-1]
                    elif i % 20 == 1:
                        phones.append(f"(495) 555-{i // 2000:02d}-{i // 20 % 100:02d}")
                        row["summary"] += "; телефон: " + phones[-1]
                    rows.append(json.dumps(row, ensure_ascii=False))
                data = ("\n".join(rows) + "\n").encode()
            archive.writestr(ZipInfo(name), data)  # fixed timestamps for a reproducible input digest
    return source, {
        "tokens": tokens,
        "phones": phones,
        "markers": MARKERS,
        "project_names": ("Северный банк", "Маяк Сервис"),
        "attachment": ("raw attachment only",),
    }


def leaks(text, groups):
    counts = {name: [text.count(value) for value in values] for name, values in groups.items()}
    # The short user ID can also occur inside a randomly generated token.
    counts["user_id"] = [len(re.findall(r"(?<!\w)u1(?!\w)", text))]
    distinct = {name: sum(n > 0 for n in values) for name, values in counts.items()}
    return {**distinct, "total": sum(distinct.values()), "occurrences": sum(map(sum, counts.values()))}


def check_output(output, groups):
    with open_data(output) as archive:
        names = archive.namelist()
        attachment_ok = names.count(ATTACHMENT) == 1 and archive.read(ATTACHMENT) == PAYLOAD
        records = {
            name: [json.loads(line) for line in archive.read(name).splitlines()]
            for name in names
            if name.endswith(".jsonl")
        }
    public_map = [json.loads(line) for line in read_artifact(output, "entity_map.jsonl").splitlines()]
    public = json.dumps([names, records, public_map], ensure_ascii=False)
    issues = records["issues.jsonl"]
    projects = records["projects.jsonl"]
    comment = records["comments.jsonl"][0]
    user = records["users.jsonl"][0]["id"]
    keys_ok = (
        [(p["id"], p["shortName"]) for p in projects] == [("p1", "BANK"), ("p2", "OPS")]
        and len(issues) == ISSUES
        and all(
            row["id"] == f"2-{i}"
            and row["idReadable"] == f"{projects[i % 2]['shortName']}-{123 + i}"
            and row["projectId"] == projects[i % 2]["id"]
            and row["reporterId"] == user
            and "/issue/BANK-123 " in row["description"]
            for i, row in enumerate(issues)
        )
        and comment["issueId"] == "2-0"
        and comment["authorId"] == user
        and "OPS-124 и BANK." in comment["text"]
        and records["articles.jsonl"][0]["projectId"] == "p2"
    )
    # Use existing neutral fragments rather than changing the workload between benchmarks.
    controls = [(comment["text"], word) for word in ("Linux", "Москва")]
    controls.extend((row["summary"], f"Задача {i}:") for i, row in enumerate(issues))
    return {
        "output_leaks": leaks(public, {**groups, "contextual": CONTEXTUAL}),
        "keys_ok": keys_ok,
        "attachment_ok": attachment_ok,
        "controls": len(controls),
        "false_replacements": sum(word not in text for text, word in controls),
    }, records


def run_once(source, output, state, groups):
    provider = RecordingProvider()
    start = time.perf_counter()
    manifest = runner.run(source, output, state, provider, source="youtrack")
    seconds = time.perf_counter() - start
    wire = "\n".join(provider.requests)
    metrics = {
        "status": manifest["status"],
        "seconds": seconds,
        "requests": len(provider.requests),
        "request_chars": sum(map(len, provider.requests)),
        "cache_hits": manifest["llm_cache_hits"],
        "request_leaks": leaks(wire, groups),
        "contextual_in_requests": sum(value in wire for value in CONTEXTUAL),
    }
    if not manifest["share_archive"]:
        metrics["error"] = json.loads(read_artifact(output, "report.json"))["error"]
        return metrics, None
    checks, records = check_output(output, groups)
    return {**metrics, **checks}, records


def main():
    with tempfile.TemporaryDirectory(prefix="hybrid-benchmark-") as temp:
        root = Path(temp)
        source, groups = generate(root)
        result = {
            "seed": SEED,
            "issues": ISSUES,
            "tokens": len(set(groups["tokens"])),
            "phones": len(set(groups["phones"])),
            "input_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        }
        result["cold"], cold = run_once(source, root / "cold", root / "state", groups)
        result["warm"], warm = run_once(source, root / "warm", root / "state", groups)
        result["same_records"] = cold is not None and cold == warm
    print(json.dumps(result, ensure_ascii=False))
    return int(any(result[phase]["status"] != "complete" for phase in ("cold", "warm")))


if __name__ == "__main__":
    raise SystemExit(main())
