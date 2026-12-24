import json
import sqlite3
from itertools import permutations

import pytest
from tools.bundles import open_data, read_artifact

from corpdata_simple_anon.engine import Engine
from corpdata_simple_anon.entities import REVIEW_PROMPT, AnonError, local_mentions, validate_entities
from corpdata_simple_anon.evaluation import evaluate
from corpdata_simple_anon.identifiers import inn_ok, ogrn_ok, snils_ok
from corpdata_simple_anon.providers import RulesProvider
from corpdata_simple_anon.runner import run
from corpdata_simple_anon.state import State
from corpdata_simple_anon.structured import scan_users, transform_record


@pytest.mark.parametrize("checker,good,bad", [
    (inn_ok, "7707083893", "7707083894"),
    (inn_ok, "500100732259", "500100732258"),
    (ogrn_ok, "1027700132195", "1027700132196"),
    (ogrn_ok, "304500116000157", "304500116000158"),
    (snils_ok, "11223344595", "11223344596"),
])
def test_requisite_checksums(checker, good, bad):
    assert checker(good)
    assert not checker(bad)
    assert not checker("0" * len(good))


def test_unlabelled_requisites_and_labeled_typos(tmp_path):
    with State(tmp_path / "state") as state:
        engine = Engine(state, RulesProvider())
        assert engine.clean("7707083893; 1027700132195; 112-233-445 95") == (
            "INN_REDACTED; OGRN_REDACTED; SNILS_REDACTED"
        )
        assert engine.clean("ИНН: 7707083894") == "ИНН: INN_REDACTED"
        assert engine.clean("ОГРН: 1027700132196") == "ОГРН: OGRN_REDACTED"
        assert engine.clean("ИНН 77\u00a00708\u202f3893") == "ИНН INN_REDACTED"


def test_technical_numbers_survive_even_if_value_is_known(tmp_path):
    with State(tmp_path / "state") as state:
        engine = Engine(state, RulesProvider())
        engine.discover("ИНН 7707083893; ОГРН 1027700132195")
        text = "task #7707083893; timestamp: 1027700132195; задача № 7707083893; версия 1.2.3; 2026-12-23"
        assert engine.clean(text) == text
        assert engine.clean("Реквизиты: 7707083893") == "Реквизиты: INN_REDACTED"


def test_protected_tokens_and_ordinary_numbers():
    assert local_mentions("USER_ID_912345678901 PERSON_NAME_1234567 EMAIL_REDACTED") == []
    assert local_mentions("1700000000000; версия 3.14.6; 2026-12-23; 42 сотрудника") == []


def test_profile_forms_share_token_without_masking_bare_given_names(tmp_path):
    with State(tmp_path / "state") as state:
        person = state.observe_user("jira", "a:jira", "1", "Иван Петров")
        female = state.observe_user("jira", "a:jira", "2", "Анна Соколова")
        maria = state.observe_user("jira", "a:jira", "3", "Мария Соколова")
        engine = Engine(state, RulesProvider())
        token = state.entity(person)["token"]
        assert engine.clean("Ивану Петрову, Иваном Петровым, Петрова Ивана") == f"{token}, {token}, {token}"
        assert engine.clean("Анне Соколовой") == state.entity(female)["token"]
        assert engine.clean("Марии Соколовой") == state.entity(maria)["token"]
        assert engine.clean("Иван работает, Петров работает") == "Иван работает, Петров работает"


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_duplicate_email_does_not_merge_accounts_in_any_order(tmp_path, order):
    profiles = [
        ("jira", "a:jira", "1", "Иван Петров", "shared@example.test"),
        ("jira", "a:jira", "2", "Павел Соколов", "shared@example.test"),
        ("figma", "a:figma", "3", "John Smith", "shared@example.test"),
    ]
    with State(tmp_path / "state") as state:
        for index in order:
            state.observe_user(*profiles[index])
        assert state.resolve_users()["issues"] == 1
        assert len({state.account(p[1], p[2])["public_id"] for p in profiles}) == 3
        assert state.identity_issues[0]["reason"] == "email_claimed_by_multiple_accounts"


def test_role_mailboxes_do_not_link_people(tmp_path):
    with State(tmp_path / "state") as state:
        a = state.observe_user("jira", "a:jira", "1", "Иван Петров", "support@example.test")
        b = state.observe_user("figma", "a:figma", "2", "John Smith", "support@example.test")
        state.resolve_users()
        assert state.root(a) != state.root(b)
        assert state.identity_issues[0]["reason"] == "shared_mailbox"


def test_late_email_conflict_preserves_published_tokens_and_reports_issue(tmp_path):
    with State(tmp_path / "state") as state:
        state.observe_user("jira", "a:jira", "1", "Иван Петров", "one@example.test")
        state.observe_user("figma", "a:figma", "2", "Ivan Petrov", "one@example.test")
        state.resolve_users()
        original = state.account("a:jira", "1")["public_id"]
        state.mark_published()
    with State(tmp_path / "state") as state:
        state.observe_user("jira", "a:jira", "3", "Павел Соколов", "one@example.test")
        assert state.resolve_users()["issues"] == 1
        assert state.account("a:jira", "1")["public_id"] == original
        assert state.account("a:jira", "3")["public_id"] != original


def test_alternate_ids_of_one_profile_are_not_email_conflicts(tmp_path):
    with State(tmp_path / "state") as state:
        scan_users({"accountId": "primary", "id": "alias", "ringId": "ring", "displayName": "Иван Петров",
                    "email": "ivan@example.test"}, state, "jira", "a", "users")
        assert state.resolve_users()["issues"] == 0
        assert len({state.account("a:jira", key)["public_id"] for key in ("primary", "alias", "ring")}) == 1


def test_old_account_schema_migrates(tmp_path):
    directory = tmp_path / "state"
    directory.mkdir()
    with sqlite3.connect(directory / "mapping.sqlite3") as connection:
        connection.execute("CREATE TABLE accounts(scope TEXT, source_id TEXT, source TEXT, entity_id INTEGER, "
                           "PRIMARY KEY(scope,source_id))")
    with State(directory) as state:
        person = state.observe_user("jira", "a:jira", "1", "Иван Петров", "ivan@example.test")
        assert state.account("a:jira", "1")["id"] == person
        assert state.resolve_users()["issues"] == 0


def test_document_number_fields_mask_numbers_but_keep_task_ids(tmp_path):
    with State(tmp_path / "state") as state:
        engine = Engine(state, RulesProvider())
        row = {"contract_number": 7707083893, "documentNumber": "DEMO-42", "task_id": "7707083893"}
        transform_record(row, engine, "jira", "a", discover=True)
        result = transform_record(row, engine, "jira", "a")
        assert result["contract_number"].startswith("DOC_ID_")
        assert result["documentNumber"].startswith("DOC_ID_")
        assert result["task_id"] == "7707083893"


def test_document_tokens_survive_repeated_discovery_and_replacement(tmp_path):
    with State(tmp_path / "state") as state:
        engine = Engine(state, RulesProvider())
        row = {"contract_number": 7707083893, "documentNumber": "DEMO-42", "inn": "7707083893"}
        transform_record(row, engine, "jira", "a", discover=True)
        result = transform_record(row, engine, "jira", "a")
        aliases = state.db.execute("SELECT * FROM aliases ORDER BY kind,norm,entity_id").fetchall()
        assert transform_record(result, engine, "jira", "a", discover=True) == result
        assert transform_record(result, engine, "jira", "a") == result
        assert state.db.execute("SELECT * FROM aliases ORDER BY kind,norm,entity_id").fetchall() == aliases


@pytest.mark.parametrize("suffix", ["json", "jsonl"])
def test_document_number_file_passes_final_verification(tmp_path, provider, suffix):
    source = tmp_path / f"input.{suffix}"
    row = {"contract_number": 7707083893, "documentNumber": "DEMO-42", "task_id": "7707083893"}
    source.write_text(json.dumps(row) + "\n")
    result = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert result["status"] == "complete" and result["files_excluded"] == 0
    with open_data(tmp_path / "out") as archive:
        cleaned = json.loads(archive.read(source.name))
    assert cleaned["contract_number"].startswith("DOC_ID_")
    assert cleaned["documentNumber"].startswith("DOC_ID_")
    assert cleaned["task_id"] == row["task_id"]
    with State(tmp_path / "state") as state:
        assert transform_record(cleaned, Engine(state, RulesProvider()), "generic", "default") == cleaned


@pytest.mark.parametrize("prefix", ["/hub/api/rest/avatar/", "https://hub.example.test/avatar/"])
def test_user_avatar_urls_do_not_reveal_original_ids_or_reach_llm(tmp_path, prefix):
    class Recording(RulesProvider):
        uses_llm = True
        identity = "test:avatar"

        def __init__(self):
            self.inputs = []

        def extract(self, text, *, prompt=""):
            self.inputs.append(text)
            return {"entities": []}

    provider = Recording()
    source = tmp_path / "input.jsonl"
    avatar = prefix + "730dace0-472c-4c36-ab33-f47e81a99cae?sign=synthetic-signature"
    user = {"$type": "User", "id": "1-42", "ringId": "730dace0-472c-4c36-ab33-f47e81a99cae",
            "fullName": "John Smith", "login": "john.demo", "email": "john@example.test", "avatarUrl": avatar}
    source.write_text(json.dumps({"reporter": user, "comments": [{"author": user, "text": "Done"}]}) + "\n")
    result = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert result["status"] == "complete"
    with open_data(tmp_path / "out") as archive:
        raw = archive.read(source.name).decode()
        record = json.loads(raw)
    assert record["reporter"]["avatarUrl"] == record["comments"][0]["author"]["avatarUrl"] == ""
    assert record["reporter"]["id"] == record["comments"][0]["author"]["id"]
    assert user["ringId"] not in raw and "synthetic-signature" not in raw
    assert all(avatar not in text and "synthetic-signature" not in text for text in provider.inputs)


class MissFirstPass:
    identity = "test:miss-first"
    uses_llm = True

    def __init__(self):
        self.prompts = []

    def extract(self, text, *, prompt=""):
        self.prompts.append((text, prompt))
        return {"entities": [{"kind": "PERSON", "text": "John Smith",
                              "canonical": "John Smith", "confidence": "high"}]
                if prompt == REVIEW_PROMPT and "John Smith" in text else []}


def test_repeated_text_is_rechecked_in_review_and_every_copy_is_replaced(tmp_path):
    source = tmp_path / "input.jsonl"
    source.write_text("\n".join(json.dumps({"id": str(i), "text": "Ask John Smith about deployment"})
                                for i in range(200)) + "\n")
    provider = MissFirstPass()
    result = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert result["status"] == "complete"
    for phase in (False, True):
        assert sum(text.count("John Smith") for text, prompt in provider.prompts
                   if (prompt == REVIEW_PROMPT) == phase) == 1
    assert result["llm_duplicate_windows_skipped_by_phase"] == {"discovery": 199, "review_1": 199}
    with open_data(tmp_path / "out") as archive:
        rows = [json.loads(line) for line in archive.read(source.name).decode().splitlines()]
    assert len(rows) == 200 and [row["id"] for row in rows] == [str(i) for i in range(200)]
    assert len({row["text"] for row in rows}) == 1
    assert "John Smith" not in rows[0]["text"] and "PERSON_NAME_" in rows[0]["text"]


def test_known_profile_fields_stay_local_and_extra_text_reaches_llm(tmp_path):
    class Recording(RulesProvider):
        uses_llm = True
        identity = "test:profile-local"

        def __init__(self):
            self.inputs = []

        def extract(self, text, *, prompt=""):
            self.inputs.append(text)
            return {"entities": [{"kind": "PERSON", "text": "Jane Doe",
                                  "canonical": "Jane Doe", "confidence": "high"}]
                    if "Jane Doe" in text else []}

    user = {"id": "1-42", "ringId": "synthetic-ring-id", "fullName": "John Smith",
            "email": "john@example.test", "phone": "+1 202 555 0143", "login": "john.demo",
            "bio": "Contact Jane Doe"}
    source = tmp_path / "input.jsonl"
    source.write_text("\n".join(json.dumps({"reporter": user}) for _ in range(50)) + "\n")
    provider = Recording()
    result = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert result["status"] == "complete"
    sent = "\n".join(provider.inputs)
    assert "Jane Doe" in sent
    for value in (user["fullName"], user["email"], user["phone"], user["ringId"]):
        assert value not in sent
    with open_data(tmp_path / "out") as archive:
        rows = [json.loads(line)["reporter"] for line in archive.read(source.name).decode().splitlines()]
    assert len(rows) == 50 and len({row["id"] for row in rows}) == 1
    assert all(row["fullName"].startswith("PERSON_NAME_") and row["bio"].startswith("Contact PERSON_NAME_")
               and row["email"] == "EMAIL_REDACTED" and row["phone"] == "PHONE_REDACTED" for row in rows)


def test_residual_pass_finds_first_pass_miss_and_renames_links(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    (source / "John Smith.txt").write_text("Ответственный: John Smith; email person@example.test")
    (source / "files.jsonl").write_text(json.dumps({"archive_path": "John Smith.txt"}) + "\n")
    provider = MissFirstPass()
    result = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert result["status"] == "complete"
    assert result["review_passes_completed"] == 1
    assert result["llm_findings_by_phase"]["review_1"] > 0
    with open_data(tmp_path / "out") as archive:
        reference = json.loads(archive.read("files.jsonl"))["archive_path"]
        assert reference in archive.namelist()
        assert "PERSON_NAME_" in reference
        assert "Smith" not in archive.read(reference).decode()
    for text, prompt in provider.prompts:
        if prompt == REVIEW_PROMPT:
            assert "person@example.test" not in text


def test_failed_review_does_not_publish_zip(tmp_path):
    class FailedReview(MissFirstPass):
        def extract(self, text, *, prompt=""):
            if prompt == REVIEW_PROMPT:
                raise AnonError("review unavailable")
            return {"entities": []}

    source = tmp_path / "input.txt"
    source.write_text("John Smith")
    result = run(source, tmp_path / "out", tmp_path / "state", FailedReview(), progress=lambda _: None)
    assert result["status"] == "failed"
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["input_full.zip"]


def test_skipped_review_is_explicit_partial(tmp_path, provider):
    source = tmp_path / "input.txt"
    source.write_text("John Smith")
    result = run(source, tmp_path / "out", tmp_path / "state", provider, review_passes=0,
                 progress=lambda _: None)
    assert result["status"] == "partial"
    assert result["review_passes_completed"] == 0


def test_shared_email_does_not_merge_users_or_mark_partial(tmp_path, provider):
    source = tmp_path / "input"
    source.mkdir()
    users = [{"source": service, "id": "1", "display_name": name, "email": "support@example.test"}
             for service, name in (("jira", "Иван Петров"), ("figma", "John Smith"))]
    (source / "users.jsonl").write_text("\n".join(json.dumps(row) for row in users))
    result = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert result["status"] == "complete" and result["identity_issues"] == 1
    with open_data(tmp_path / "out") as archive:
        cleaned = [json.loads(row) for row in archive.read("users.jsonl").decode().splitlines()]
    assert len({user["id"] for user in cleaned}) == 2
    assert all(user["email"] == "EMAIL_REDACTED" for user in cleaned)
    report = json.loads(read_artifact(tmp_path / "out", "report.json").decode())
    assert report["identity_issues"][0]["email"] == "support@example.test"
    for name in ("entity_map.jsonl", "local_manifest.json"):
        assert "support@example.test" not in read_artifact(tmp_path / "out", name).decode()


def test_llm_cannot_change_contact_or_bind_to_existing_token():
    with pytest.raises(AnonError, match="canonicalization"):
        validate_entities({"entities": [{"kind": "EMAIL", "text": "one@example.test",
                                         "canonical": "other@example.test", "confidence": "high"}]},
                          "one@example.test")
    with pytest.raises(AnonError, match="pseudonym"):
        validate_entities({"entities": [{"kind": "PERSON", "text": "John Smith",
                                         "canonical": "PERSON_NAME_1234567", "confidence": "high"}]},
                          "John Smith")


def test_unsupported_canonical_name_does_not_link_to_another_person(tmp_path):
    mentions = validate_entities({"entities": [{"kind": "PERSON", "text": "John Smith",
                                                "canonical": "Ivan Petrov", "confidence": "high"}]}, "John Smith")
    assert mentions[0].canonical == "John Smith" and mentions[0].uncertain
    with State(tmp_path / "state") as state:
        known = state.observe_user("jira", "a:jira", "1", "Ivan Petrov")
        assert state.learn(mentions[0]) == "John Smith"
        assert state.entity(known)["canonical"] != "john smith"
        assert state.find_person("John Smith") is None


def test_unproven_canonical_name_is_skipped_without_marking_partial(tmp_path):
    class UnsupportedCanonical(MissFirstPass):
        def extract(self, text, *, prompt=""):
            return {"entities": [{"kind": "PERSON", "text": "John Smith",
                                  "canonical": "Ivan Petrov", "confidence": "high"}]
                    if "John Smith" in text else []}

    source = tmp_path / "input.txt"
    source.write_text("John Smith")
    result = run(source, tmp_path / "out", tmp_path / "state", UnsupportedCanonical(),
                 progress=lambda _: None)
    assert result["status"] == "complete" and result["uncertain_canonicalizations"] > 0
    with open_data(tmp_path / "out") as archive:
        assert archive.read("input.txt").decode() == "John Smith"
    report = json.loads(read_artifact(tmp_path / "out", "report.json").decode())
    assert report["skipped_uncertain"] == [
        {"kind": "PERSON", "text": "John Smith", "reason": "unsupported_canonicalization"}
    ]
    assert not read_artifact(tmp_path / "out", "entity_map.jsonl").decode()


def test_evaluation_measures_misses_and_false_positives_without_sending_labels(tmp_path):
    class Imperfect(MissFirstPass):
        def extract(self, text, *, prompt=""):
            assert "ANNOTATION_ONLY" not in text
            return {"entities": [{"kind": "PERSON", "text": "ordinary",
                                  "canonical": "ordinary", "confidence": "high"}]
                    if "ordinary" in text else []}

    source = tmp_path / "set.jsonl"
    source.write_text(json.dumps({"id": "ANNOTATION_ONLY", "text": "John Smith ordinary one@example.test",
                                  "expected": [{"kind": "PERSON", "text": "John Smith"},
                                               {"kind": "EMAIL", "text": "one@example.test"}]}) + "\n")
    output = tmp_path / "metrics.json"
    result = evaluate(source, output, Imperfect(), review_passes=0)
    assert result["total"] == {"tp": 1, "fp": 1, "fn": 1, "precision": .5, "recall": .5, "f1": .5}
    assert result["by_kind"]["PERSON"]["fn"] == 1
    assert "John Smith" not in output.read_text() and "one@example.test" not in output.read_text()
    with pytest.raises(AnonError, match="already exists"):
        evaluate(source, output, Imperfect())


def test_evaluation_includes_review_findings(tmp_path):
    source = tmp_path / "set.jsonl"
    source.write_text(json.dumps({"text": "John Smith", "expected": [{"kind": "PERSON", "text": "John Smith"}]})
                      + "\n")
    assert evaluate(source, tmp_path / "metrics.json", MissFirstPass())["total"]["recall"] == 1
