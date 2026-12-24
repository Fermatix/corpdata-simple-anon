from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote

from bundles import open_data

USER_TOKEN = re.compile(r"USER_ID_\d+")
PERSON_TOKEN = re.compile(r"PERSON_NAME_\d+")
HANDLE_TOKEN = re.compile(r"@?HANDLE_\d+")
CONTENT_FIELDS = {"text", "textPreview", "summary", "description", "wikifiedDescription"}


def rows(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def sample(source, destination, percent, seed):
    count = sum(1 for _ in rows(source))
    chosen = set(random.Random(seed).sample(range(count), math.ceil(count * percent / 100)))
    destination.mkdir(parents=True, mode=0o700, exist_ok=False)
    output = destination / "youtrack" / "issues.jsonl"
    output.parent.mkdir(mode=0o700)
    digest = hashlib.sha256()
    sample_digest = hashlib.sha256()
    with source.open("rb") as stream, output.open("wb") as target:
        index = 0
        for line in stream:
            digest.update(line)
            if not line.strip():
                continue
            if index in chosen:
                target.write(line)
                sample_digest.update(line)
            index += 1
    output.chmod(0o600)
    metadata = {
        "source": str(source.resolve()), "source_records": count,
        "sample_records": len(chosen), "percent": len(chosen) / count * 100,
        "seed": seed, "source_sha256": digest.hexdigest(),
        "sample_sha256": sample_digest.hexdigest(),
        "selected_record_numbers": [i + 1 for i in sorted(chosen)],
    }
    path = destination / "sample-private.json"
    path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    path.chmod(0o600)
    return {k: v for k, v in metadata.items() if k not in {"source", "selected_record_numbers"}}


def pairs(before, after, path=()):
    yield path, before, after
    if isinstance(before, dict) and isinstance(after, dict):
        for key in before.keys() & after.keys():
            yield from pairs(before[key], after[key], (*path, key))
    elif isinstance(before, list) and isinstance(after, list):
        for index, (first, second) in enumerate(zip(before, after)):
            yield from pairs(first, second, (*path, index))


def audit(source, archive, output):
    counts = Counter()
    issues = []
    source_ids = defaultdict(set)
    names = set()
    texts = []
    with open_data(archive) as packed:
        with packed.open("youtrack/issues.jsonl") as stream:
            cleaned = [json.loads(line) for line in stream if line.strip()]
    original = list(rows(source))
    counts["records_before"] = len(original)
    counts["records_after"] = len(cleaned)

    def check(category, valid, row, path):
        counts[category + "_checked"] += 1
        if not valid:
            counts[category + "_failed"] += 1
            issues.append({"category": category, "record": row, "path": list(path)})

    for row_number, (before_row, after_row) in enumerate(zip(original, cleaned), 1):
        for path, first, second in pairs(before_row, after_row):
            if isinstance(first, dict):
                check("object_keys", isinstance(second, dict) and first.keys() == second.keys(),
                      row_number, path)
                if first.get("$type") == "User" and isinstance(second, dict):
                    counts["user_objects"] += 1
                    for field in ("id", "ringId", "fullName", "name", "email", "login"):
                        if not first.get(field):
                            continue
                        value = str(second.get(field, ""))
                        if field in {"id", "ringId"}:
                            valid = bool(USER_TOKEN.fullmatch(value))
                        elif field in {"name", "fullName"}:
                            valid = bool(PERSON_TOKEN.fullmatch(value))
                            if len(first[field].split()) >= 2:
                                names.add(first[field])
                        elif field == "email":
                            valid = value == "EMAIL_REDACTED"
                        else:

                            valid = bool(HANDLE_TOKEN.fullmatch(value)) or (
                                "@" in first[field] and value == "EMAIL_REDACTED"
                            )
                        check("user_" + field, valid, row_number, (*path, field))
                    if first.get("id"):
                        source_ids[first["id"]].add(str(second.get("id", "")))
                    if first.get("ringId") and first.get("id"):
                        check("user_id_ring_link", second.get("id") == second.get("ringId"),
                              row_number, path)
                    avatar = unquote(str(second.get("avatarUrl") or "")).casefold()
                    if first.get("avatarUrl"):
                        identity = [str(first.get(k) or "").casefold()
                                    for k in ("ringId", "login", "email")]
                        check("avatar_identity_removed", not any(x in avatar for x in identity if len(x) >= 4),
                              row_number, (*path, "avatarUrl"))
                else:
                    for field in ("id", "idReadable", "key", "numberInProject", "created", "updated"):
                        if field in first and not isinstance(first[field], (dict, list)):
                            check("technical_" + field, first[field] == second.get(field),
                                  row_number, (*path, field))
            if isinstance(first, list):
                check("list_length", isinstance(second, list) and len(first) == len(second), row_number, path)
            if path and path[-1] == "$type":
                check("type_tag", first == second, row_number, path)
            if isinstance(first, str) and path and path[-1] in CONTENT_FIELDS:
                texts.append((row_number, path, first, str(second)))

    for identifier, replacements in source_ids.items():
        counts["unique_source_users"] += 1
        if len(replacements) != 1:
            counts["user_consistency_failed"] += 1
    for _, _, first, second in texts:
        for name in names:
            pattern = re.compile(r"(?<!\w)" + r"\s+".join(re.escape(p) for p in name.split()) + r"(?!\w)", re.I)
            counts["known_full_name_occurrences_before"] += len(pattern.findall(first))
            counts["known_full_name_occurrences_after"] += len(pattern.findall(second))

    report = {
        "schema": "corpdata-simple-anon.real-youtrack-audit.v1",
        "scope": "structured User fields, technical fields, known literal full names",
        "limits": "Not an estimate of overall PII recall or free-text precision; attachments are references only.",
        "counts": dict(sorted(counts.items())),
        "failures_first_200": issues[:200],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"counts": report["counts"], "report": str(output)}


def main():
    root = argparse.ArgumentParser(description="Sample and audit a YouTrack JSONL export")
    commands = root.add_subparsers(dest="command", required=True)
    create = commands.add_parser("sample")
    create.add_argument("source", type=Path)
    create.add_argument("destination", type=Path)
    create.add_argument("--percent", type=float, default=2)
    create.add_argument("--seed", type=int, default=20261223)
    inspect = commands.add_parser("audit")
    inspect.add_argument("source", type=Path)
    inspect.add_argument("archive", type=Path)
    inspect.add_argument("--output", type=Path, required=True)
    args = root.parse_args()
    if args.command == "sample":
        if not 0 < args.percent <= 100:
            root.error("--percent must be in (0, 100]")
        result = sample(args.source, args.destination, args.percent, args.seed)
    else:
        result = audit(args.source, args.archive, args.output)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
