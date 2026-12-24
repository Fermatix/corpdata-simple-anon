import argparse
import csv
import io
import json
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "observed_corpus"
TEXT = "Иван Петров; ivan@example.test; +7 (999) 123-45-67; ИНН 7707083893; ОГРН 1027700132195."
REFERENCE_FIELDS = {"userid", "memberuserids", "authorid", "creatorid", "ownerid"}


def keyname(value):
    return re.sub(r"[^a-z0-9]", "", value.lower())


def field_paths(value, prefix=""):
    result = set()
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else key
            result.add(path)
            result.update(field_paths(child, path))
    elif isinstance(value, list):
        for child in value:
            result.update(field_paths(child, prefix + "[]"))
    return result


def select_shapes(rows):
    samples = [(row, field_paths(row)) for row in rows]
    remaining = set().union(*(paths for _, paths in samples))
    selected = []
    while remaining:
        row, paths = max(samples, key=lambda pair: len(pair[1] & remaining))
        selected.append(row)
        remaining.difference_update(paths)
    return selected


class Synthetic:
    def __init__(self, service):
        self.user_id = f"compat-{service}-user"
        self.identifiers = {}

    def value(self, value, key="", user=False):
        field = keyname(key)
        if isinstance(value, dict):
            user = "username" in value and "id" in value
            return {name: self.value(child, name, user) for name, child in value.items()}
        if isinstance(value, list):
            return [self.value(child, key, user) for child in value]
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int):
            return 1798106400000 if field.endswith("at") else 1
        if isinstance(value, float):
            return 1.5
        if not value:
            return ""
        if field in REFERENCE_FIELDS or user and field == "id":
            return self.user_id
        if field in {"firstname", "lastname", "fullname", "displayname"} and user:
            return {"firstname": "Иван", "lastname": "Петров"}.get(field, "Иван Петров")
        if field in {"username", "login", "nickname"} and user:
            return "compat.demo"
        if field in {"email", "emailaddress"}:
            return "ivan@example.test"
        if field == "type":
            return "O"
        if "url" in field:
            return "https://example.test/synthetic"
        if field.endswith("id") or field in {"name", "emoji", "emojiname"}:
            if field in {"emoji", "emojiname"}:
                return "eyes"
            if value not in self.identifiers:
                self.identifiers[value] = f"synthetic-id-{len(self.identifiers) + 1}"
            return self.identifiers[value]
        if "дата" in key.lower():
            return "2026-12-24T10:00:00Z"
        return TEXT


def encode(rows):
    return "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows)


def write_service(service, groups, sampled):
    destination = ROOT / service
    destination.mkdir(parents=True, exist_ok=True)
    synthetic = Synthetic(service)
    contract = {"basis": "Observed local corpus schema with entirely synthetic scalar values",
                "sampled_records": sampled, "files": {}}
    for filename, rows in groups.items():
        selected = select_shapes(rows)
        values = [synthetic.value(row) for row in selected]
        path = destination / filename
        if path.suffix == ".json":
            content = json.dumps(values, ensure_ascii=False, separators=(",", ":")) + "\n"
        else:
            content = encode(values)
        path.write_text(content, encoding="utf-8")
        contract["files"][filename] = {"fixture_records": len(values), "field_paths": sorted(
            set().union(*(field_paths(row) for row in values)))}
    return contract


def jira(paths):
    groups = defaultdict(list)
    sampled = 0
    for path in paths:
        if path.suffix != ".json" or path.stat().st_size > 32 * 1024**2:
            continue
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(value, list) or not value or not isinstance(value[0], dict):
            continue
        if not any("задач" in key.lower() or "описан" in key.lower() for key in value[0]):
            continue
        groups["issues.json"].extend(value[:32])
        sampled += min(32, len(value))
        if sampled >= 256:
            break
    if not groups:
        raise ValueError("No Jira issue records found")
    result = write_service("jira", groups, sampled)
    result["basis"] = "Observed local Jira tabular corpus JSON, including legacy column labels; synthetic values; not native API JSON"
    return result


def mattermost(paths):
    groups = defaultdict(list)
    sampled = 0
    post_files = 0
    for path in paths:
        if path.suffix not in {".json", ".jsonl"} or path.stat().st_size > 32 * 1024**2:
            continue
        if path.suffix == ".jsonl":
            if post_files >= 8:
                continue
            with path.open(encoding="utf-8-sig") as stream:
                rows = [json.loads(line) for _, line in zip(range(32), stream) if line.strip()]
            if rows and isinstance(rows[0], dict) and "message" in rows[0] and "userid" in rows[0]:
                groups["posts.jsonl"].extend(rows)
                sampled += len(rows)
                post_files += 1
            continue
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        rows = value if isinstance(value, list) else [value]
        if not rows or not isinstance(rows[0], dict):
            continue
        first = rows[0]
        if "username" in first and "id" in first:
            name = "users.json"
        elif "member_user_ids" in first:
            name = "channels.json"
        elif "userid" in first and "channelid" in first:
            name = "members.json"
        else:
            continue
        if len(groups[name]) >= 32:
            continue
        rows = rows[:32 - len(groups[name])]
        groups[name].extend(rows)
        sampled += len(rows)
    if not all(name in groups for name in ("users.json", "channels.json", "members.json", "posts.jsonl")):
        raise ValueError("Missing Mattermost record types")
    result = write_service("mattermost", groups, sampled)
    result["basis"] = "Observed local Mattermost snapshot schema with compact field names and synthetic values"
    return result


def tables(service, paths):
    destination = ROOT / service
    destination.mkdir(parents=True, exist_ok=True)
    contract = {"basis": "Observed local corpus CSV layout; not a native service API export", "files": {}}
    seen = set()
    for path in paths:
        if path.suffix != ".csv":
            continue
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream)
            header = next(reader)
            rows = [row for _, row in zip(range(32), reader)]
        if tuple(header) in seen:
            continue
        seen.add(tuple(header))
        name = f"table-{len(seen)}.csv"
        values = [[TEXT if field else "" for field in row] for row in rows]
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerows([header, *values])
        (destination / name).write_text(output.getvalue(), encoding="utf-8", newline="")
        contract["files"][name] = {"columns": header, "fixture_records": len(values)}
    if not seen:
        raise ValueError("No corpus tables found")
    return contract


def main():
    parser = argparse.ArgumentParser(description="Build synthetic fixtures from local corpus field shapes")
    parser.add_argument("corpus", type=Path)
    args = parser.parse_args()
    candidates = defaultdict(list)
    for path in sorted(args.corpus.rglob("*")):
        if not path.is_file() or path.suffix not in {".json", ".jsonl", ".csv"}:
            continue
        parts = path.relative_to(args.corpus).parts[:-1]
        if any("attachment" in part.lower() for part in parts):
            continue
        for service in ("jira", "mattermost", "trello", "figma"):
            if service in "/".join(parts).lower():
                candidates[service].append(path)
                break
    result = {"jira": jira(candidates["jira"]), "mattermost": mattermost(candidates["mattermost"]),
              "trello": tables("trello", candidates["trello"]), "figma": tables("figma", candidates["figma"])}
    (ROOT.parent / "observed_corpus_schema.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({service: {"files": len(data["files"]),
                                 "fixture_records": sum(f["fixture_records"] for f in data["files"].values())}
                      for service, data in result.items()}, indent=2))


if __name__ == "__main__":
    main()
