import csv
import hashlib
import io
import json
import shutil
import zipfile
from itertools import permutations
from pathlib import Path

import pytest
from tools.bundles import open_data, read_artifact

from corpdata_simple_anon import cli
from corpdata_simple_anon.runner import run

FIXTURES = Path(__file__).parent / "fixtures" / "dataexporter"
SERVICES = ("jira", "youtrack", "mattermost", "confluence", "trello", "figma")
FILE_COUNTS = {"jira": 10, "youtrack": 72, "mattermost": 24, "confluence": 110, "trello": 34, "figma": 8}
CONTRACT = json.loads((FIXTURES.parent / "dataexporter_schema.json").read_text())
PRIVATE_VALUES = ("Иван", "Петров", "Анна", "Соколова", "ivan@example.test", "anna@example.test",
                  "123-45-67", "7707083893", "1027700132195", "compat.demo", "compat.reviewer")
LINKS = {
    "jira": {
        "issues.jsonl": [(0, "fields", "assignee", "accountId"),
                          (0, "fields", "reporter", "accountId"), (0, "fields", "creator", "accountId"),
                          (0, "fields", "customfield_10002", "accountId"),
                          (0, "fields", "description", "content", 0, "content", 1, "attrs", "id")],
        "projects/TEAM/history.jsonl": [(0, "changelog", "histories", 0, "author", "accountId")],
    },
    "youtrack": {
        "issues.jsonl": [(0, "reporter", "id"), (0, "updater", "id"),
                          (0, "customFields", 0, "value", 0, "id"),
                          (0, "watchers", "issueWatchers", 0, "id"), (0, "voters", "voters", 0, "id")],
        "issues/i-1/comments.jsonl": [(0, "author", "id")],
    },
    "mattermost": {
        "posts.jsonl": [(0, "user_id"), (0, "metadata", "reactions", 0, "user_id"),
                         (0, "metadata", "acknowledgements", 0, "user_id"), (0, "participants", 0, "user_id")],
        "channels/abc/posts.jsonl": [(0, "user_id")],
        "report.json": [(0, "inventory", "objects", 8, "id")],
    },
    "confluence": {
        "pages.jsonl": [(0, "authorId"), (0, "ownerId"), (0, "lastOwnerId"),
                         (0, "version", "authorId"), (0, "history", "createdBy", "id"),
                         (0, "history", "lastUpdated", "by", "id"),
                         (0, "restrictions", "read", "restrictions", "user", "results", 0, "id")],
        "pages/1/comments.jsonl": [(0, "listings", 0, "version", "authorId")],
    },
    "trello": {
        "boards/archived/cards.jsonl": [(0, "idMembers", 0), (0, "idMemberCreator"),
                                         (0, "idMembersVoted", 0), (0, "membersVoted", 0, "id")],
        "boards/archived/history.jsonl": [(0, "memberCreator", "id")],
        "boards/archived/members.jsonl": [(0, "id")],
    },
    "figma": {
        "files/K/comments.jsonl": [(0, "user", "id")],
        "files/K/history.jsonl": [(0, "version", "user", "id")],
        "files/K/reactions.jsonl": [(0, "user", "id")],
    },
}
REVIEWER_LINKS = {
    "jira": {
        "issues.jsonl": [(0, "fields", "comment", "comments", 0, "author", "accountId"),
                          (0, "fields", "worklog", "worklogs", 0, "author", "accountId"),
                          (0, "fields", "watches", "watchers", 1, "accountId"),
                          (0, "fields", "votes", "voters", 0, "accountId")],
    },
    "youtrack": {
        "issues.jsonl": [(0, "customFields", 0, "value", 1, "id"),
                          (0, "customFields", 0, "value", 1, "ringId"),
                          (0, "watchers", "issueWatchers", 1, "id"), (0, "voters", "voters", 1, "id")],
    },
    "mattermost": {
        "posts.jsonl": [(0, "metadata", "reactions", 1, "user_id"),
                         (0, "metadata", "acknowledgements", 1, "user_id"), (0, "participants", 1, "user_id")],
        "channels/abc/members.jsonl": [(0, "user_id")],
        "channels/abc/reactions.jsonl": [(0, "user_id")],
    },
    "confluence": {
        "pages.jsonl": [(0, "history", "contributors", "publishers", "users", 0, "id"),
                         (0, "restrictions", "read", "restrictions", "user", "results", 1, "id"),
                         (0, "properties", "results", 0, "version", "authorId"),
                         (0, "likes", "results", 0, "accountId")],
        "pages/1/likes/users.jsonl": [(0, "accountId")],
        "groups/g/members.jsonl": [(0, "id")],
    },
    "trello": {
        "boards/archived/cards.jsonl": [(0, "idMembers", 1), (0, "idMembersVoted", 1),
                                         (0, "membersVoted", 1, "id")],
        "boards/archived/checklists.jsonl": [(0, "checkItems", 0, "idMember")],
        "boards/archived/history.jsonl": [(1, "memberCreator", "id"), (1, "idMemberCreator")],
        "boards/archived/memberships.jsonl": [(0, "idMember")],
    },
    "figma": {
        "files/K/comments.jsonl": [(1, "user", "id")],
        "files/K/history.jsonl": [(1, "version", "user", "id")],
        "files/K/reactions.jsonl": [(1, "user", "id")],
    },
}
PRESERVED = {
    "jira": {"issues.jsonl": [(0, "id"), (0, "key"), (0, "fields", "project", "key"),
                              (0, "fields", "status"), (0, "fields", "labels"), (0, "fields", "timetracking")]},
    "youtrack": {"issues.jsonl": [(0, "id"), (1, "id"), (0, "unmodeled"), (0, "project"),
                                  (0, "customFields", 1), (0, "visibility"), (0, "updated")]},
    "mattermost": {"posts.jsonl": [(0, "id"), (0, "channel_id"), (0, "create_at"), (0, "root_id"),
                                    (0, "metadata", "embeds"), (0, "metadata", "priority")]},
    "confluence": {"pages.jsonl": [(0, "id"), (0, "extra"), (1, "status"), (0, "_links"),
                                    (0, "operations"), (0, "body", "view", "representation")]},
    "trello": {"boards/archived/cards.jsonl": [(0, "id"), (0, "attachments"), (0, "closed"),
                                                (0, "name"), (0, "badges"), (0, "idBoard"), (0, "idList")]},
    "figma": {"files/K/document.jsonl": [(0, "version"), (0, "document", "id")],
              "files/K/reactions.jsonl": [(0, "emoji"), (0, "comment_id")]},
}


def records(value):
    return [json.loads(line) for line in value.decode("utf-8-sig").splitlines() if line.strip()]


def at(value, path):
    for key in path:
        value = value[key]
    return value


def structure(value):
    if isinstance(value, dict):
        return {key: structure(child) for key, child in value.items()}
    if isinstance(value, list):
        return [structure(child) for child in value]
    return type(value).__name__


def snapshot(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def check_files(original, archive):
    assert set(archive.namelist()) == set(original)
    for name, before in original.items():
        after = archive.read(name)
        text = after.decode("utf-8-sig")
        assert all(raw not in text for raw in PRIVATE_VALUES), name
        if name.endswith(".jsonl"):
            assert structure(records(after)) == structure(records(before)), name
        elif name.endswith(".json"):
            assert structure(json.loads(after)) == structure(json.loads(before)), name
        elif name.endswith(".csv"):
            old = list(csv.reader(io.StringIO(before.decode("utf-8-sig"), newline="")))
            new = list(csv.reader(io.StringIO(text, newline="")))
            assert old[0] == new[0], name
            assert len(old) == len(new), name
            assert all(len(row) == len(new[0]) for row in new), name


def check_service(service, original, archive, prefix=""):
    users = records(archive.read(prefix + "users.jsonl"))
    assert len(users) == 2
    assert len({user["id"] for user in users}) == 2
    assert len({user["display_name"] for user in users}) == 2
    for user, links in zip(users, (LINKS, REVIEWER_LINKS)):
        assert user["id"].startswith("USER_ID_")
        assert user["display_name"].startswith("PERSON_NAME_")
        assert user["email"] == "EMAIL_REDACTED"
        for name, paths in links[service].items():
            data = archive.read(prefix + name)
            cleaned = records(data) if name.endswith(".jsonl") else [json.loads(data)]
            for path in paths:
                assert at(cleaned, path) == user["id"], (name, path)
    for name, paths in PRESERVED[service].items():
        before, after = records(original[prefix + name]), records(archive.read(prefix + name))
        for path in paths:
            old, new = at(before, path), at(after, path)
            if service == 'youtrack' and path == (0, 'project'):
                assert new['name'].startswith('PROJECT_') and new['name'] != old['name']
                assert new == {**old, 'name': new['name']}
            else:
                assert old == new, (name, path)
    combined = "\n".join(archive.read(prefix + name).decode("utf-8-sig") for name in LINKS[service])
    for token in ("EMAIL_REDACTED", "PHONE_REDACTED", "INN_REDACTED", "OGRN_REDACTED"):
        assert token in combined
    for name in original:
        if name.startswith(prefix):
            text = archive.read(name).decode("utf-8-sig")
            assert f"compat-{service}-user" not in text, name
            assert f"compat-{service}-reviewer" not in text, name
    return tuple(user["id"] for user in users)


def check_schema(service, original):
    contract = CONTRACT["services"][service]
    assert len(original) == contract["file_count"]
    found, counts = set(), {}
    for name, data in original.items():
        if not name.endswith((".json", ".jsonl")):
            continue
        rows = records(data) if name.endswith(".jsonl") else [json.loads(data)]
        counts[name] = len(rows)
        if name != "report.json":
            for row in rows:
                found.update(field_paths(row))
    assert counts == contract["records_per_file"]
    assert found == set(contract["field_paths"])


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


def process(tmp_path, provider, root, kind, source="generic"):
    original = snapshot(root)
    input_path = root
    if kind == "zip":
        input_path = tmp_path / "export.zip"
        with zipfile.ZipFile(input_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, value in original.items():
                archive.writestr(name, value)
    manifest = run(input_path, tmp_path / "output", tmp_path / "state", provider,
                   source=source, progress=lambda _: None)
    assert manifest["status"] == "complete"
    assert manifest["files_processed"] == len(original)
    assert manifest["files_excluded"] == 0
    assert snapshot(root) == original
    return original, tmp_path / "output" / manifest["share_archive"]


@pytest.mark.parametrize("service", SERVICES)
@pytest.mark.parametrize("kind", ["directory", "zip"])
def test_dataexporter_service_fixture(tmp_path, provider, service, kind):
    root = tmp_path / "input"
    shutil.copytree(FIXTURES / service, root)
    original, output = process(tmp_path, provider, root, kind)
    assert len(original) == FILE_COUNTS[service]
    check_schema(service, original)
    with open_data(output) as archive:
        check_files(original, archive)
        check_service(service, original, archive)


@pytest.mark.parametrize("kind", ["directory", "zip"])
def test_dataexporter_cross_service_fixture(tmp_path, provider, kind):
    assert {path.name for path in FIXTURES.iterdir() if path.is_dir()} == set(SERVICES)
    assert set(CONTRACT["services"]) == set(SERVICES)
    root = tmp_path / "input"
    shutil.copytree(FIXTURES, root)
    original, output = process(tmp_path, provider, root, kind)
    assert len(original) == sum(FILE_COUNTS.values())
    with open_data(output) as archive:
        check_files(original, archive)
        accounts = [check_service(service, original, archive, service + "/") for service in SERVICES]
        assert len({pair[0] for pair in accounts}) == 1
        assert len({pair[1] for pair in accounts}) == 1
        users = set(accounts[0])
        assert len(users) == 2
    public = read_artifact(tmp_path / "output", "entity_map.jsonl")
    assert all(value not in public.decode() for value in PRIVATE_VALUES)
    linked = [row for row in records(public) if row.get("entity_id") in users]
    assert len(linked) == 2
    assert all(row["sources"] == sorted(SERVICES) for row in linked)


@pytest.mark.parametrize("kind", ["directory", "zip"])
@pytest.mark.parametrize("order", [*permutations(("youtrack", "mattermost", "jira")), SERVICES, SERVICES[::-1]])
def test_sequential_sources_reuse_default_company_mapping(tmp_path, monkeypatch, capsys, provider, kind, order):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(cli, "make_provider", lambda *_: type(provider)())
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("Company mapping must be reused automatically"))
    output = tmp_path / "output"
    previous_packages, seen = {}, set()
    initial_users = initial_names = fingerprint = None
    for service in order:
        root = tmp_path / "exports" / service
        shutil.copytree(FIXTURES / service, root)
        original = snapshot(root)
        source = root
        if kind == "zip":
            source = root.with_suffix(".zip")
            with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, value in original.items():
                    archive.writestr(name, value)
        assert cli.main(["run", str(source)]) == 0
        console = capsys.readouterr()
        assert console.err == ""
        assert "Status: complete;" in console.out and "Company mapping saved:" in console.out
        with zipfile.ZipFile(output / (service + "_full.zip")) as package:
            manifest = json.loads(package.read("result/local_manifest.json"))
        assert manifest["mapping_reused"] == bool(seen)
        assert manifest["mapping_people_before"] == (2 if seen else 0)
        assert manifest["mapping_people_after"] == 2
        seen.add(service)
        assert manifest["mapping_sources"] == sorted(seen)
        if fingerprint is None:
            fingerprint = manifest["tenant_fingerprint"]
        assert manifest["tenant_fingerprint"] == fingerprint
        share = output / (service + "_share.zip")
        with open_data(share) as archive:
            check_files(original, archive)
            users = check_service(service, original, archive)
            names = tuple(row["display_name"] for row in records(archive.read("users.jsonl")))
        if initial_users is None:
            initial_users, initial_names = users, names
        assert users == initial_users
        assert names == initial_names
        with zipfile.ZipFile(share) as package:
            public = records(package.read("entity_map.jsonl"))
        assert {row["entity_id"] for row in public} == set(initial_users)
        assert all(row["sources"] == sorted(seen) for row in public)
        for name, digest in previous_packages.items():
            assert hashlib.sha256((output / name).read_bytes()).digest() == digest
        for suffix in ("_full.zip", "_share.zip"):
            path = output / (service + suffix)
            previous_packages[path.name] = hashlib.sha256(path.read_bytes()).digest()
        assert snapshot(root) == original


@pytest.mark.parametrize("service", ["jira", "mattermost", "trello", "figma"])
@pytest.mark.parametrize("kind", ["directory", "zip"])
def test_observed_corpus_formats(tmp_path, provider, service, kind):
    root = tmp_path / "input"
    shutil.copytree(FIXTURES.parent / "observed_corpus" / service, root / service)
    contract = json.loads((FIXTURES.parent / "observed_corpus_schema.json").read_text())[service]
    original, output = process(tmp_path, provider, root, kind)
    assert set(original) == {service + "/" + name for name in contract["files"]}
    with open_data(output) as archive:
        check_files(original, archive)
        for name, expected in contract["files"].items():
            data = original[service + "/" + name]
            if name.endswith(".csv"):
                rows = list(csv.reader(io.StringIO(data.decode())))
                assert rows[0] == expected["columns"]
                assert len(rows) - 1 == expected["fixture_records"]
                continue
            rows = records(data) if name.endswith(".jsonl") else json.loads(data)
            assert len(rows) == expected["fixture_records"]
            assert set().union(*(field_paths(row) for row in rows)) == set(expected["field_paths"])
        if service == "mattermost":
            user = json.loads(archive.read("mattermost/users.json"))[0]
            assert user["id"].startswith("USER_ID_")
            channels = json.loads(archive.read("mattermost/channels.json"))
            for channel in channels:
                assert channel["member_user_ids"]
                assert all(identifier == user["id"] for identifier in channel["member_user_ids"])
            members = json.loads(archive.read("mattermost/members.json"))
            assert all(member["userid"] == user["id"] for member in members)
            posts = records(archive.read("mattermost/posts.jsonl"))
            assert all(post["userid"] == user["id"] for post in posts)
            for name in original:
                assert "compat-mattermost-user" not in archive.read(name).decode(), name
