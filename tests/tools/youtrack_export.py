from __future__ import annotations

import hashlib
import json
import re
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

from bundles import open_data, read_artifact
from check_youtrack_sample import pairs

from corpdata_simple_anon.entities import EMAIL_RE
from corpdata_simple_anon.structured import HANDLE_KEYS, NAME_KEYS, TECHNICAL_KEYS, keyname

USER = re.compile(r"USER_ID_\d+")
PERSON = re.compile(r"PERSON_NAME_\d+")
HANDLE = re.compile(r"@?HANDLE_\d+")
def rank(seed, name, identifier):
    return hashlib.sha256(f"{seed}\0{name}\0{identifier}".encode()).hexdigest()


def select_entities(archive, name, count, seed, features, forced=()):
    pools = defaultdict(list)
    total = 0
    digest = hashlib.sha256()
    with archive.open(name) as stream:
        for line in stream:
            digest.update(line)
            if not line.strip():
                continue
            total += 1
            row = json.loads(line)
            if len(line) > 32768:
                continue
            identifier = row["id"]
            item = (rank(seed, name, identifier), total, row, line)
            categories = ["all"]
            if identifier in forced:
                categories.append("forced")
            for feature in features:
                info = archive.NameToInfo.get(f"{Path(name).stem}/{identifier}/{feature}.jsonl")
                if info and info.file_size:
                    categories.append(feature)
            for category in categories:
                pools[category] = sorted([*pools[category], item], key=lambda x: x[0])[:count]
    selected = {}
    for item in pools["forced"]:
        selected[item[2]["id"]] = item
    for category in features:
        if pools[category] and len(selected) < count:
            item = pools[category][0]
            selected[item[2]["id"]] = item
    for item in pools["all"]:
        if len(selected) >= count:
            break
        selected[item[2]["id"]] = item
    return sorted(selected.values(), key=lambda x: x[1]), total, digest.hexdigest()


def bounded_rows(archive, name, limit, predicate=lambda row: True, scan_limit=None, row_limit=65536):
    chosen, numbers, scanned, digest = [], [], 0, hashlib.sha256()
    if name not in archive.NameToInfo:
        return chosen, numbers, scanned, digest.hexdigest()
    with archive.open(name) as stream:
        for line in stream:
            digest.update(line)
            if not line.strip():
                continue
            scanned += 1
            row = json.loads(line)
            if len(line) <= row_limit and predicate(row):
                chosen.append(line)
                numbers.append(scanned)
                if len(chosen) >= limit:
                    break
            if scan_limit and scanned >= scan_limit:
                break
    return chosen, numbers, scanned, digest.hexdigest()


def sample_export(source, target, metadata_path, *, issues=10, articles=3, seed=20261224):
    stat = source.stat()
    files = {}
    metadata = {
        "schema": "corpdata-simple-anon.youtrack-export-sample.v1",
        "source": str(source.resolve()), "source_bytes": stat.st_size,
        "source_mtime_ns": stat.st_mtime_ns, "seed": seed,
        "sampling": "Seeded feature-stratified entities; bounded related files and catalogs; full user roster.",
        "attachment_payloads_included": False,
        "limits": "A format and linkage smoke test, not a representative accuracy benchmark. References may point outside the slice.",
    }
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with zipfile.ZipFile(source) as source_zip, zipfile.ZipFile(
        target, "x", compression=zipfile.ZIP_DEFLATED
    ) as sample_zip:
        metadata["source_files"] = len([i for i in source_zip.infolist() if not i.is_dir()])

        def put(name, lines, numbers, scanned, digest):
            data = b"".join(lines)
            sample_zip.writestr(name, data)
            files[name] = {
                "records": len(lines), "source_record_numbers": numbers, "source_records_scanned": scanned,
                "source_prefix_sha256": digest, "source_member_bytes": source_zip.getinfo(name).file_size,
                "sample_bytes": len(data), "sample_sha256": hashlib.sha256(data).hexdigest(),
            }

        def take(name, limit=3, predicate=lambda row: True, scan_limit=None, row_limit=65536):
            if name in source_zip.NameToInfo and name not in files:
                put(name, *bounded_rows(source_zip, name, limit, predicate, scan_limit, row_limit))

        activities = bounded_rows(source_zip, "issues/activities.jsonl", 6)
        anchors = {json.loads(line).get("target", {}).get("id") for line in activities[0]}
        chosen_issues, total, digest = select_entities(
            source_zip, "issues.jsonl", issues, seed, ("reactions", "vcsChanges", "tags", "comments"), anchors
        )
        put("issues.jsonl", [x[3] for x in chosen_issues], [x[1] for x in chosen_issues], total, digest)
        metadata.update(source_issues=total, sample_issues=len(chosen_issues),
                        issue_percent=100 * len(chosen_issues) / total if total else 0)
        chosen_articles, total, digest = select_entities(
            source_zip, "articles.jsonl", articles, seed, ("reactions", "tags", "comments")
        )
        put("articles.jsonl", [x[3] for x in chosen_articles], [x[1] for x in chosen_articles], total, digest)
        metadata.update(source_articles=total, sample_articles=len(chosen_articles))
        if "issues/activities.jsonl" in source_zip.NameToInfo:
            put("issues/activities.jsonl", *activities)
        issue_ids = {x[2]["id"] for x in chosen_issues}
        article_ids = {x[2]["id"] for x in chosen_articles}
        project_ids = {
            x[2]["project"]["id"] for x in [*chosen_issues, *chosen_articles]
            if isinstance(x[2].get("project"), dict) and x[2]["project"].get("id")
        }
        for family, selected in (("issues", chosen_issues), ("articles", chosen_articles)):
            for item in selected:
                prefix = f"{family}/{item[2]['id']}/"
                for info in source_zip.infolist():
                    if info.filename.startswith(prefix) and info.filename.endswith(".jsonl"):
                        limit = 30 if Path(info.filename).stem == "customFields" else 4
                        take(info.filename, limit)
        take("users.jsonl", 100000)
        take("projects.jsonl", len(project_ids), lambda row: row.get("id") in project_ids)
        for identifier in sorted(project_ids):
            prefix = f"projects/{identifier}/"
            for suffix in ("settings", "team", "timeTrackingSettings", "customFields", "history"):
                take(prefix + suffix + ".jsonl", 12 if suffix == "customFields" else 3)
            take(prefix + "issues.jsonl", issues, lambda row: row.get("id") in issue_ids)
            take(prefix + "articles.jsonl", articles, lambda row: row.get("id") in article_ids)
        for name in (
            "articles/activities.jsonl", "workItems.jsonl", "groups.jsonl", "agiles.jsonl",
            "assignedRoles.jsonl", "permissions.jsonl", "roles.jsonl", "savedQueries.jsonl", "tags.jsonl",
            "files.jsonl", "issueLinkTypes.jsonl", "admin/organizations.jsonl", "admin/timeTrackingSettings.jsonl",
        ):
            take(name, 6 if name.endswith(("activities.jsonl", "workItems.jsonl")) else 2)
        for family, children in (("groups", ("users", "ownUsers", "subGroups")), ("agiles", ("sprints",))):
            if family + ".jsonl" not in files:
                continue
            with sample_zip.open(family + ".jsonl") as stream:
                selected = [json.loads(line)["id"] for line in stream if line.strip()]
            for identifier in selected:
                for child in children:
                    take(f"{family}/{identifier}/{child}.jsonl", 3)
        admin_families = set()
        for info in source_zip.infolist():
            if not info.filename.startswith("admin/") or not info.filename.endswith(".jsonl"):
                continue
            family = re.sub(r"/\d+(?:-\d+)?/", "/*/", info.filename)
            if family in admin_families or not info.file_size or len(admin_families) >= 24:
                continue
            admin_families.add(family)
            take(info.filename, 1, row_limit=16384)
    metadata["files"] = files
    metadata["sample_files"] = len(files)
    metadata["sample_records"] = sum(item["records"] for item in files.values())
    metadata["sample_bytes"] = sum(item["sample_bytes"] for item in files.values())
    metadata["sample_zip_sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return metadata


def audit_export(source, output, report_path):
    counts, failures = Counter(), []
    users, aliases, names = defaultdict(set), defaultdict(set), set()
    content = []
    manifest = json.loads(read_artifact(output, "report.json"))
    paths = {row["path"]: row["output_path"] for row in manifest["files"] if row["status"] == "processed"}

    def check(category, valid, file, record=0, path=()):
        counts[category + "_checked"] += 1
        if not valid:
            counts[category + "_failed"] += 1
            failures.append({"category": category, "file": file, "record": record, "path": list(path)})

    with zipfile.ZipFile(source) as original, open_data(output) as cleaned:
        check("file_set", set(cleaned.namelist()) == set(paths.values()), "")
        for filename in original.namelist():
            check("file_present", filename in paths, filename)
            if filename not in paths:
                continue
            before = [json.loads(x) for x in original.read(filename).splitlines() if x.strip()]
            after = [json.loads(x) for x in cleaned.read(paths[filename]).splitlines() if x.strip()]
            check("record_count", len(before) == len(after), filename)
            counts["records_before"] += len(before)
            counts["records_after"] += len(after)
            counts["files"] += 1
            for record, (first_row, second_row) in enumerate(zip(before, after), 1):
                for path, first, second in pairs(first_row, second_row):
                    if isinstance(first, dict):
                        check("object_keys", isinstance(second, dict) and first.keys() == second.keys(),
                              filename, record, path)
                        if not isinstance(second, dict):
                            continue
                        is_user = first.get("$type") in {"User", "VcsUnresolvedUser"} or (
                            filename == "users.jsonl" and "username" in first and "display_name" in first
                        ) or (
                            "$type" not in first and "accountId" in first and "displayName" in first
                        )
                        if is_user:
                            counts["user_objects"] += 1
                            identifier = first.get("id") or first.get("ringId")
                            for field, raw in first.items():
                                normalized = keyname(field)
                                value = second.get(field)
                                if not raw or not isinstance(raw, (str, int)):
                                    continue
                                if normalized in {"id", "ringid", "userid", "accountid"}:
                                    check("user_id", bool(USER.fullmatch(str(value))), filename, record,
                                          (*path, field))
                                    aliases[str(raw)].add(str(value))
                                elif normalized in NAME_KEYS:
                                    check("user_name", bool(PERSON.fullmatch(str(value))), filename, record,
                                          (*path, field))
                                    if isinstance(raw, str) and len(raw.split()) >= 2:
                                        names.add(raw)
                                elif normalized in HANDLE_KEYS:
                                    valid = bool(HANDLE.fullmatch(str(value))) or (
                                        bool(EMAIL_RE.fullmatch(str(raw))) and value == "EMAIL_REDACTED"
                                    )
                                    check("user_handle", valid, filename, record, (*path, field))
                                elif normalized == "email":
                                    check("user_email", value == "EMAIL_REDACTED", filename, record,
                                          (*path, field))
                                elif normalized == "avatarurl":
                                    check("user_avatar", value == "", filename, record, (*path, field))
                            if identifier:
                                users[str(identifier)].add((second.get("id"), second.get("fullName")))
                            if first.get("id") and first.get("ringId"):
                                check("user_ring_link", second.get("id") == second.get("ringId"),
                                      filename, record, path)
                        else:
                            for key, raw in first.items():
                                if (keyname(key) in TECHNICAL_KEYS | {"ringid", "created", "updated"}
                                        and not isinstance(raw, (dict, list))):
                                    check("technical_field", raw == second.get(key), filename, record,
                                          (*path, key))
                    elif isinstance(first, list):
                        check("list_length", isinstance(second, list) and len(first) == len(second),
                              filename, record, path)
                    elif path and path[-1] == "$type":
                        check("type_tag", first == second, filename, record, path)
                    elif isinstance(first, str) and isinstance(second, str):
                        counts["email_matches_before"] += len(EMAIL_RE.findall(first))
                        counts["email_matches_after"] += len(EMAIL_RE.findall(second))
                        content.append((first, second))
                    elif type(first) is not str:
                        check("nontext_value", first == second, filename, record, path)
    for values in users.values():
        check("user_consistency", len({v[0] for v in values}) == 1, "")
    for values in aliases.values():
        check("user_alias_consistency", len(values) == 1, "")
    mapping = [json.loads(line) for line in read_artifact(output, "entity_map.jsonl").splitlines() if line.strip()]
    mapped_ids = set()
    for row in mapping:
        check("public_mapping_id", bool(USER.fullmatch(row.get("entity_id", ""))), "entity_map.jsonl")
        check("public_mapping_name", bool(PERSON.fullmatch(row.get("person_name", ""))), "entity_map.jsonl")
        check("public_mapping_handles", all(HANDLE.fullmatch(v) for v in row.get("handles", [])),
              "entity_map.jsonl")
        check("public_mapping_fields", set(row) == {
            "entity_id", "person_name", "sources", "handles", "contacts",
            "previous_entity_ids", "previous_person_names",
        }, "entity_map.jsonl")
        check("public_mapping_sources", row.get("sources") in ([], ["youtrack"]), "entity_map.jsonl")
        check("public_mapping_contacts", all(
            key in {"email", "phone"} and value == key.upper() + "_REDACTED"
            for key, value in row.get("contacts", {}).items()
        ), "entity_map.jsonl")
        for key, pattern in (("previous_entity_ids", USER), ("previous_person_names", PERSON)):
            check("public_mapping_history", all(pattern.fullmatch(v) for v in row.get(key, [])),
                  "entity_map.jsonl")
        mapped_ids.add(row.get("entity_id"))
    for values in aliases.values():
        check("user_mapping_link", values <= mapped_ids, "entity_map.jsonl")
    for name in names:
        pattern = re.compile(r"(?<!\w)" + r"\s+".join(re.escape(x) for x in name.split()) + r"(?!\w)", re.I)
        for before, after in content:
            counts["known_full_name_occurrences_before"] += len(pattern.findall(before))
            counts["known_full_name_occurrences_after"] += len(pattern.findall(after))
    check("email_removal", counts["email_matches_after"] == 0, "")
    counts["unique_source_users"] = len(users)
    counts["public_mapping_entities"] = len(mapping)
    result = {
        "schema": "corpdata-simple-anon.youtrack-export-audit.v1",
        "passed": not any(v for k, v in counts.items() if k.endswith("_failed")),
        "limits": "Schema, explicit User objects, technical metadata, email patterns and literal names; no overall PII precision/recall estimate. Uncertain free-text names may remain.",
        "counts": dict(sorted(counts.items())), "failures_first_200": failures[:200],
    }
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result
