import json
import sqlite3

import pytest
from tools.bundles import open_data, read_artifact

from corpdata_simple_anon import cli
from corpdata_simple_anon.engine import Engine
from corpdata_simple_anon.entities import SCHEMA, AnonError, Mention, validate_entities
from corpdata_simple_anon.providers import RulesProvider
from corpdata_simple_anon.runner import run
from corpdata_simple_anon.state import State
from corpdata_simple_anon.structured import transform_record


class ConfidenceProvider:
    uses_llm = True

    def __init__(self, confidence):
        self.confidence = confidence
        self.identity = f"test:certainty:{confidence}"

    def extract(self, text, *, prompt=""):
        row = {"kind": "PERSON", "text": "John Smith", "canonical": "John Smith"}
        if self.confidence is not None:
            row["confidence"] = self.confidence
        return {"entities": [row] if row["text"] in text else []}


@pytest.mark.parametrize("confidence", ["medium", "low", None])
def test_uncertain_findings_remain_verbatim_and_reports_are_private(tmp_path, confidence):
    source = tmp_path / "input.txt"
    source.write_text("Ask John Smith; email demo@example.test", encoding="utf-8")
    output = tmp_path / "out"
    manifest = run(source, output, tmp_path / "state", ConfidenceProvider(confidence),
                   progress=lambda _: None)
    reason = "missing_confidence" if confidence is None else "model_uncertainty"
    assert manifest["status"] == "complete"
    assert manifest["replacement_policy"] == "certain_only"
    assert manifest["uncertain_candidates_skipped"] == 1
    assert manifest["uncertain_candidates_by_reason"] == {reason: 1}
    assert not manifest["llm_findings_by_phase"]
    with open_data(output) as archive:
        assert archive.read("input.txt").decode() == "Ask John Smith; email EMAIL_REDACTED"
    assert not read_artifact(output, "entity_map.jsonl").decode()
    report = json.loads(read_artifact(output, "report.json").decode())
    assert report["skipped_uncertain"] == [{"kind": "PERSON", "text": "John Smith", "reason": reason}]
    assert "John Smith" not in read_artifact(output, "local_manifest.json").decode()
    with State(tmp_path / "state") as state:
        assert state.find_person("John Smith") is None
        assert not state.db.execute("SELECT 1 FROM entities WHERE kind='PERSON'").fetchone()


def test_high_confidence_findings_are_still_replaced(tmp_path):
    source = tmp_path / "input.txt"
    source.write_text("Ask John Smith", encoding="utf-8")
    manifest = run(source, tmp_path / "out", tmp_path / "state", ConfidenceProvider("high"),
                   progress=lambda _: None)
    assert manifest["status"] == "complete"
    assert manifest["uncertain_candidates_skipped"] == 0
    with open_data(tmp_path / "out") as archive:
        assert archive.read("input.txt").decode().startswith("Ask PERSON_NAME_")


def test_cached_uncertain_findings_remain_unchanged_on_next_run(tmp_path):
    source = tmp_path / "input.txt"
    source.write_text("John Smith", encoding="utf-8")
    for number in range(2):
        output = tmp_path / f"out-{number}"
        manifest = run(source, output, tmp_path / "state", ConfidenceProvider("low"),
                       progress=lambda _: None)
        assert manifest["status"] == "complete"
        assert manifest["uncertain_candidates_skipped"] == 1
        if number:
            assert manifest["llm_cache_hits"] > 0 and manifest["llm_requests"] == 0
        with open_data(output) as archive:
            assert archive.read("input.txt").decode() == "John Smith"


def test_cli_uncertainty_completes_successfully(tmp_path, monkeypatch, capsys):
    source = tmp_path / "input.txt"
    source.write_text("Ask John Smith; email demo@example.test", encoding="utf-8")
    output = tmp_path / "output"
    monkeypatch.setattr(cli, "make_provider", lambda *args: ConfidenceProvider("low"))
    assert cli.main(["run", str(source), "--state", str(tmp_path / "state"),
                     "--output", str(output)]) == 0
    console = capsys.readouterr()
    assert console.err == ""
    assert "Status: complete;" in console.out and "Company mapping saved:" in console.out
    with open_data(output) as archive:
        assert archive.read("input.txt").decode() == "Ask John Smith; email EMAIL_REDACTED"


def test_uncertainty_does_not_hide_excluded_files(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    (source / "input.txt").write_text("Ask John Smith", encoding="utf-8")
    (source / "picture.png").write_bytes(b"unchecked image")
    output = tmp_path / "out"
    manifest = run(source, output, tmp_path / "state", ConfidenceProvider("low"),
                   progress=lambda _: None)
    assert manifest["status"] == "partial"
    assert manifest["files_excluded"] == 1
    assert manifest["uncertain_candidates_skipped"] == 1
    with open_data(output) as archive:
        assert archive.namelist() == ["input.txt"]
        assert archive.read("input.txt").decode() == "Ask John Smith"


@pytest.mark.parametrize("confidence", ["unknown", 1, True, None, []])
def test_invalid_confidence_is_rejected(confidence):
    row = {"kind": "PERSON", "text": "John Smith", "canonical": "John Smith", "confidence": confidence}
    with pytest.raises(AnonError, match="confidence"):
        validate_entities({"entities": [row]}, "John Smith")


def test_provider_contract_requires_an_explicit_confidence():
    item = SCHEMA["properties"]["entities"]["items"]
    assert "confidence" in item["required"]
    assert item["properties"]["confidence"]["enum"] == ["high", "medium", "low"]


def test_doubtful_full_name_protects_a_known_shorter_alias(tmp_path):
    with State(tmp_path / "state") as state:
        short = state.learn(Mention("PERSON", "Smith", "Smith"))
        state.learn(Mention("PERSON", "John Smith", "John Smith", True, "unsupported_canonicalization"))
        engine = Engine(state, RulesProvider())
        assert engine.clean("John Smith; Smith") == f"John Smith; {short}"


@pytest.mark.parametrize("kind,raw", [
    ("PERSON", "John"), ("HANDLE", "John"), ("HANDLE", "Smith"),
])
def test_doubtful_short_fragment_does_not_block_a_known_full_name(tmp_path, kind, raw):
    with State(tmp_path / "state") as state:
        user = state.observe_user("youtrack", "a:youtrack", "1", "John Smith")
        state.learn(Mention(kind, raw, raw, True, "model_uncertainty"))
        token = state.entity(user)["token"]
        assert Engine(state, RulesProvider()).clean(f"John Smith; {raw}") == f"{token}; {raw}"


@pytest.mark.parametrize("kind,raw,expected", [
    ("EMAIL", "john@example.test", "EMAIL_REDACTED"),
    ("HANDLE", "john", "EMAIL_REDACTED"),
    ("PHONE", "+7 (999) 123-45-67", "PHONE_REDACTED"),
])
def test_local_contact_detection_is_independent_of_model_doubt(tmp_path, kind, raw, expected):
    text = "john@example.test" if kind == "HANDLE" else raw
    with State(tmp_path / "state") as state:
        state.learn(Mention(kind, raw, raw, True, "model_uncertainty"))
        assert Engine(state, RulesProvider()).clean(text) == expected


@pytest.mark.parametrize("field,value", [
    ("login", "jsmith"), ("username", "jsmith"), ("handle", "@jsmith"),
    ("login", "john@example.test"),
])
def test_profile_login_is_certain_while_doubtful_free_text_stays_unchanged(tmp_path, field, value):
    with State(tmp_path / "state") as state:
        user = state.observe_user("youtrack", "a:youtrack", "1", "John Smith", handle=value)
        state.learn(Mention("HANDLE", value, value, True, "model_uncertainty"))
        engine = Engine(state, RulesProvider())
        source = {"id": "1", "fullName": "John Smith", field: value}
        result = transform_record(source, engine, "youtrack", "a")
        expected = "EMAIL_REDACTED" if "@" in value[1:] else state.observe_handle(value, user)
        assert result[field] == expected
        assert result["id"] == state.entity(user)["public_id"]
        assert engine.clean(value) == (expected if "@" in value[1:] else value)


def test_ambiguous_name_cannot_be_learned_as_a_third_person(tmp_path):
    with State(tmp_path / "state") as state:
        for identifier in ("1", "2"):
            state.observe_user("jira", "a:jira", identifier, "Иван Петров")
        assert state.learn(Mention("PERSON", "Ивану Петрову", "Иван Петров")) == "Ивану Петрову"
        assert state.db.execute("SELECT count(*) FROM entities").fetchone()[0] == 2
        engine = Engine(state, RulesProvider())
        assert engine.clean("Ответ Ивану Петрову") == "Ответ Ивану Петрову"


def test_conflicting_known_person_aliases_are_not_reassigned(tmp_path):
    with State(tmp_path / "state") as state:
        first = state.observe_user("jira", "a:jira", "1", "John Smith")
        second = state.observe_user("jira", "a:jira", "2", "Ivan Petrov")
        assert state.learn(Mention("PERSON", "John Smith", "Ivan Petrov")) == "John Smith"
        assert state.find_person("John Smith") == first
        assert state.find_person("Ivan Petrov") == second
        assert Engine(state, RulesProvider()).clean("John Smith") == "John Smith"


def test_ambiguous_text_is_preserved_while_identified_profiles_stay_consistent(tmp_path, provider):
    source = tmp_path / "users.jsonl"
    users = [{"source": "jira", "id": identifier, "display_name": "Иван Петров"}
             for identifier in ("1", "2")]
    source.write_text(json.dumps({"users": users, "text": "Ответ: Иван Петров"}, ensure_ascii=False) + "\n")
    manifest = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "complete" and manifest["files_processed"] == 1
    assert manifest["ambiguous_person_aliases"] == 1
    with open_data(tmp_path / "out") as archive:
        result = json.loads(archive.read("users.jsonl"))
    assert result["text"] == "Ответ: Иван Петров"
    assert len({user["display_name"] for user in result["users"]}) == 2
    assert all(user["display_name"].startswith("PERSON_NAME_") for user in result["users"])
    assert all(user["id"].startswith("USER_ID_") for user in result["users"])
    assert len(read_artifact(tmp_path / "out", "entity_map.jsonl").decode().splitlines()) == 2


def test_legacy_aliases_require_reconfirmation_and_keep_tokens(tmp_path):
    directory = tmp_path / "state"
    with State(directory) as state:
        original = state.learn(Mention("PERSON", "John Smith", "John Smith"))
        state.mark_published()
    with sqlite3.connect(directory / "mapping.sqlite3") as connection:
        connection.executescript("""
            ALTER TABLE aliases RENAME TO aliases_newer;
            CREATE TABLE aliases (
                kind TEXT NOT NULL, norm TEXT NOT NULL, raw TEXT NOT NULL,
                entity_id INTEGER NOT NULL DEFAULT 0, token TEXT NOT NULL,
                PRIMARY KEY(kind,norm,entity_id));
            INSERT INTO aliases SELECT kind,norm,raw,entity_id,token FROM aliases_newer;
            DROP TABLE aliases_newer;
            UPDATE meta SET value='2' WHERE key='schema_version';
        """)
    with State(directory) as state:
        engine = Engine(state, RulesProvider())
        assert state.find_person("John Smith") is None
        assert engine.clean("John Smith") == "John Smith"
        assert state.uncertainty_counts() == {"unverified_legacy_alias": 1}
        public = tmp_path / "map.jsonl"
        state.export_public(public)
        assert not public.read_text()
        assert state.learn(Mention("PERSON", "John Smith", "John Smith")) == original
        assert engine.clean("John Smith") == original
        assert not state.skipped_uncertain
        assert state.db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "3"


def test_merge_keeps_unverified_legacy_aliases_unverified(tmp_path):
    with State(tmp_path / "state") as state:
        first = state.observe_user("jira", "a:jira", "1", "John Smith")
        second = state.observe_user("figma", "a:figma", "2", "Ivan Petrov")
        state.add_alias("PERSON", "Unproven Name", state.entity(second)["token"], second, verified=False)
        state.merge(first, second)
        assert Engine(state, RulesProvider()).clean("Unproven Name") == "Unproven Name"
        assert state.db.execute("SELECT verified FROM aliases WHERE norm='unproven name'").fetchone()[0] == 0


def test_merge_does_not_downgrade_a_confirmed_alias(tmp_path):
    with State(tmp_path / "state") as state:
        first = state.observe_user("jira", "a:jira", "1", "John Smith")
        second = state.observe_user("figma", "a:figma", "2", "Ivan Petrov")
        state.add_alias("PERSON", "John Smith", state.entity(second)["token"], second, verified=False)
        state.merge(first, second)
        assert Engine(state, RulesProvider()).clean("John Smith") == state.entity(first)["token"]
        assert state.db.execute("SELECT verified FROM aliases WHERE norm='john smith'").fetchone()[0] == 1


def test_service_metadata_is_preserved_even_when_it_matches_a_handle(tmp_path):
    with State(tmp_path / "state") as state:
        token = state.learn(Mention("HANDLE", "eyes", "eyes"))
        state.learn(Mention("HANDLE", "Reaction", "Reaction"))
        engine = Engine(state, RulesProvider())
        row = {"$type": "Reaction", "reaction": "eyes", "emptyFieldText": "eyes", "text": "@eyes"}
        result = transform_record(row, engine, "youtrack", "a")
        assert result == {"$type": "Reaction", "reaction": "eyes", "emptyFieldText": "eyes", "text": f"@{token}"}


@pytest.mark.parametrize("object_kind,scope,is_user", [
    ("profile", "user", True), ("profile", "channel", False), ("channel", "user", False),
])
def test_exporter_inventory_changes_only_explicit_user_profile_ids(tmp_path, object_kind, scope, is_user):
    with State(tmp_path / "state") as state:
        identifier = state.observe_user("mattermost", "a:mattermost", "account-1", "John Smith")
        engine = Engine(state, RulesProvider())
        row = {"object": object_kind, "scope": scope, "id": "account-1", "count": 1,
               "status": "ok", "path": "users.jsonl"}
        cleaned = transform_record(row, engine, "mattermost", "a")
        expected_id = state.entity(identifier)["public_id"] if is_user else row["id"]
        assert cleaned == {**row, "id": expected_id}


@pytest.mark.parametrize("confidence", ["medium", "low", None, "high"])
def test_changed_project_canonical_is_not_learned(tmp_path, confidence):
    row = {"kind": "PROJECT", "text": "sampleboard-dev", "canonical": "sampleboard"}
    if confidence:
        row["confidence"] = confidence
    valid = {"kind": "PROJECT", "text": "nextboard", "canonical": "nextboard", "confidence": "high"}
    with State(tmp_path / "state") as state:
        rejected, accepted = validate_entities({"entities": [row, valid]}, "sampleboard-dev and nextboard")
        assert rejected.uncertain and rejected.canonical == row["text"]
        assert state.learn(rejected) == row["text"]
        assert state.learn(accepted).startswith("PROJECT_")
        assert list(state.matching_aliases("sampleboard-dev sampleboard")) == []
