import json
import re

import pytest

from corpdata_simple_anon.engine import Engine
from corpdata_simple_anon.entities import AnonError, Mention
from corpdata_simple_anon.providers import RulesProvider
from corpdata_simple_anon.state import State
from corpdata_simple_anon.structured import scan_users, transform_record


def test_typed_youtrack_references_link_without_contact_fields(tmp_path):
    profile = {"$type": "User", "id": "account-1", "ringId": "ring-1", "name": "Ada Lovelace"}
    reference = {"defaultValues": [{"$type": "User", "id": "account-1", "ringId": "ring-1"}]}
    with State(tmp_path / "state") as state:
        scan_users(reference, state, "youtrack", "default")
        scan_users(profile, state, "youtrack", "default", "users")
        state.resolve_users()
        engine = Engine(state, RulesProvider())
        user = transform_record(profile, engine, "youtrack", "default", "users")
        cleaned = transform_record(reference, engine, "youtrack", "default")["defaultValues"][0]
        assert cleaned["id"] == cleaned["ringId"] == user["id"]
        assert user["name"].startswith("PERSON_NAME_")
        assert cleaned["$type"] == "User"


@pytest.mark.parametrize("context,record", [
    ("team", {"$type": "ProjectTeam", "id": "team-1", "ringId": "ring-team-1", "name": "Platform"}),
    ("users", {"$type": "UserGroup", "id": "group-1", "name": "Engineers"}),
    ("user", {"$type": "UserBundle", "id": "bundle-1", "isUpdateable": True}),
    ("emailSettings", {"$type": "EmailSettings", "id": "settings-1", "login": "mail-service"}),
    ("team", {"id": "untyped-team", "name": "Platform"}),
])
def test_youtrack_typed_nonusers_preserve_technical_identity(tmp_path, context, record):
    with State(tmp_path / "state") as state:
        scan_users(record, state, "youtrack", "default", context)
        state.resolve_users()
        engine = Engine(state, RulesProvider())
        assert transform_record(record, engine, "youtrack", "default", context) == record
        assert state.db.execute("SELECT count(*) FROM accounts").fetchone()[0] == 0


def test_youtrack_unresolved_vcs_author_is_a_person(tmp_path):
    author = {"$type": "VcsUnresolvedUser", "id": "vcs-1", "name": "Ada Lovelace", "login": "ada-vcs"}
    with State(tmp_path / "state") as state:
        scan_users(author, state, "youtrack", "default", "author")
        engine = Engine(state, RulesProvider())
        cleaned = transform_record(author, engine, "youtrack", "default", "author")
        assert cleaned["id"].startswith("USER_ID_")
        assert cleaned["name"].startswith("PERSON_NAME_")
        assert cleaned["login"].startswith("HANDLE_")
        assert cleaned["$type"] == "VcsUnresolvedUser"


def test_state_persists_and_tenants_differ(tmp_path):
    with State(tmp_path / "one") as state:
        token = state.learn(Mention("PERSON", "Ивану Петрову", "Иван Петров"))
        fingerprint = state.fingerprint
    with State(tmp_path / "one") as state:
        assert state.learn(Mention("PERSON", "Иван Петров", "Иван Петров")) == token
        assert state.fingerprint == fingerprint
    with State(tmp_path / "two") as state:
        assert state.fingerprint != fingerprint
        assert state.learn(Mention("PERSON", "Иван Петров", "Иван Петров")) != token


def test_same_surname_does_not_merge_people(tmp_path):
    with State(tmp_path / "state") as state:
        first = state.observe_user("jira", "default:jira", "one", "Иван Петров")
        second = state.observe_user("jira", "default:jira", "two", "Павел Петров")
        assert first != second
        assert state.entity(first)["token"] != state.entity(second)["token"]
        assert state.entity(first)["public_id"] != state.entity(second)["public_id"]


def test_link_by_email_and_keep_public_map_source_free(tmp_path):
    with State(tmp_path / "state") as state:
        first = state.observe_user(
            "jira", "default:jira", "sensitive-account-id", "Иван Петров", "ivan@example.test", "ivan.login"
        )
        second = state.observe_user(
            "youtrack", "default:youtrack", "sensitive-ring-id", "Ivan Petrov", "IVAN@example.test"
        )
        state.resolve_users()
        assert state.root(first) == state.root(second)
        engine = Engine(state, RulesProvider())
        assert engine.clean("Иван Петров") == engine.clean("Ivan Petrov")
        public = tmp_path / "map.jsonl"
        state.export_public(public)
        raw = public.read_text()
        for value in ("sensitive", "Петров", "Petrov", "ivan@example", "ivan.login", state.salt.hex()):
            assert value not in raw
        row = json.loads(raw)
        assert row["sources"] == ["jira", "youtrack"]
        assert re.fullmatch(r"USER_ID_9\d{11}", row["entity_id"])


@pytest.mark.parametrize("email", ["EMAIL_REDACTED", "hidden", "***@example.test", "u***@example.test", "user@example"])
def test_hidden_or_invalid_emails_do_not_link_people_between_runs(tmp_path, email):
    original_ids = set()
    for source in ("youtrack", "mattermost", "jira"):
        with State(tmp_path / "state") as state:
            state.observe_user(source, "default:" + source, "one", "John Smith", email)
            assert state.resolve_users()["linked_by_email"] == 0
            current = state.account("default:" + source, "one")["public_id"]
            assert current not in original_ids
            original_ids.add(current)
            assert state.identity_issues[0]["reason"] == "invalid_email"
            state.mark_published()


@pytest.mark.parametrize("reverse", [False, True])
def test_transitive_email_links_do_not_merge_conflicting_source_profiles(tmp_path, reverse):
    profiles = [
        ("youtrack", "default:youtrack", "first", "John Smith", "first@example.test"),
        ("mattermost", "default:mattermost", "bridge", "Ivan Petrov", "first@example.test"),
        ("mattermost", "default:mattermost", "bridge", "Ivan Petrov", "second@example.test"),
        ("youtrack", "default:youtrack", "second", "Anna Sokolova", "second@example.test"),
    ]
    with State(tmp_path / "state") as state:
        for profile in reversed(profiles) if reverse else profiles:
            state.observe_user(*profile)
        result = state.resolve_users()
        assert result == {"linked_by_email": 0, "issues": 1}
        assert state.identity_issues[0]["reason"] == "conflicting_source_accounts"
        assert len({state.account(profile[1], profile[2])["public_id"] for profile in profiles}) == 3


def test_late_transitive_conflict_keeps_previous_mapping_and_new_profile_separate(tmp_path):
    directory = tmp_path / "state"
    with State(directory) as state:
        state.observe_user("youtrack", "default:youtrack", "one", "John Smith", "first@example.test")
        state.observe_user("mattermost", "default:mattermost", "one", "Ivan Petrov", "first@example.test")
        state.observe_user("mattermost", "default:mattermost", "one", "Ivan Petrov", "second@example.test")
        state.resolve_users()
        previous = state.account("default:youtrack", "one")
        state.mark_published()
    with State(directory) as state:
        state.observe_user("youtrack", "default:youtrack", "two", "Anna Sokolova", "second@example.test")
        assert state.resolve_users() == {"linked_by_email": 0, "issues": 1}
        assert state.identity_issues[0]["reason"] == "conflicting_source_accounts"
        assert state.account("default:youtrack", "one") == previous
        assert state.account("default:mattermost", "one") == previous
        assert state.account("default:youtrack", "two")["public_id"] != previous["public_id"]


def test_ambiguous_names_do_not_unify_accounts(tmp_path):
    with State(tmp_path / "state") as state:
        a = state.observe_user("jira", "a:jira", "1", "Иван Петров")
        b = state.observe_user("jira", "a:jira", "2", "Иван Петров")
        assert a != b
        assert state.find_person("Иван Петров") is None
        engine = Engine(state, RulesProvider())
        masked = engine.clean("Ответ: Иван Петров")
        assert masked == "Ответ: Иван Петров"
        assert state.ambiguous_count() == 1
        assert state.db.execute("SELECT count(*) FROM entities").fetchone()[0] == 2


def test_merge_late_email_rebinds_all_aliases(tmp_path):
    with State(tmp_path / "state") as state:
        a = state.observe_user("jira", "a:jira", "1", "Иван Петров")
        b = state.observe_user("figma", "a:figma", "2", "Ivan Petrov", "ivan@example.test")
        assert a != b
        old_public_id = state.entity(b)["public_id"]
        old_name_token = state.entity(b)["token"]
        state.mark_published()
        state.observe_user("jira", "a:jira", "1", "Иван Петров", "ivan@example.test")
        state.resolve_users()
        assert state.account("a:jira", "1")["public_id"] == state.account("a:figma", "2")["public_id"]
        assert state.find_person("Иван Петров") == state.find_person("Ivan Petrov")
        public = tmp_path / "map.jsonl"
        state.export_public(public)
        row = json.loads(public.read_text())
        assert old_public_id in row["previous_entity_ids"]
        assert old_name_token in row["previous_person_names"]


def test_tenant_import_and_mismatch(tmp_path):
    tenant = tmp_path / "tenant.yaml"
    tenant.write_text("slug: test\nsalt: '" + "11" * 32 + "'\nmint_version: 1\n")
    with State(tmp_path / "state", tenant) as state:
        assert state.version == 1
        assert state.salt.hex() == "11" * 32
        assert re.fullmatch(r"PERSON_NAME_1\d{3}00", state.mint("PERSON_NAME", "петров"))
    tenant.write_text("salt: " + "22" * 32 + "\nmint_version: 2\n")
    with pytest.raises(AnonError, match="different"):
        State(tmp_path / "state", tenant)
    assert not (tmp_path / "state" / "run.lock").exists()


def test_exclusive_state_lock(tmp_path):
    with State(tmp_path / "state"):
        with pytest.raises(AnonError, match="in use"):
            State(tmp_path / "state")
    assert not (tmp_path / "state" / "run.lock").exists()


@pytest.mark.parametrize(
    "version,expected",
    [
        (1, ["PERSON_NAME_122200", "HANDLE_6050", "DOC_ID_36861", "USER_ID_912247219013"]),
        (2, ["PERSON_NAME_5951122", "HANDLE_5811050", "DOC_ID_6635861", "USER_ID_912247219013"]),
    ],
)
def test_golden_tokens_from_actual_anon_pipeline(tmp_path, version, expected):

    tenant = tmp_path / "tenant.yaml"
    tenant.write_text("salt: " + "11" * 32 + f"\nmint_version: {version}\n")
    with State(tmp_path / "state", tenant) as state:
        actual = [
            state.mint(kind, seed)
            for kind, seed in (
                ("PERSON_NAME", "петров"),
                ("HANDLE", "ivan.demo"),
                ("DOC_ID", "DEMO-42"),
                ("USER_ID", "demo-jira-user-1"),
            )
        ]
        assert actual == expected
