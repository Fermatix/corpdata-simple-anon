import hashlib
import json
import zipfile

import pytest
from tools.bundles import open_data, read_artifact

from corpdata_simple_anon import cli
from corpdata_simple_anon.entities import AnonError
from corpdata_simple_anon.providers import RulesProvider
from corpdata_simple_anon.runner import run


def execute(tmp_path, source, provider, name="output"):
    return run(source, tmp_path / name, tmp_path / "state", provider, progress=lambda _: None)


@pytest.mark.parametrize("output", [None, "custom-result"])
def test_cli_default_output_and_override(tmp_path, monkeypatch, export, provider, output):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "make_provider", lambda *args: provider)
    args = ["run", str(export), "--state", "state"]
    if output:
        args.extend(["--output", output])
    assert cli.main(args) == 0
    target = tmp_path / (output or "output")
    assert json.loads(read_artifact(target, "local_manifest.json"))["status"] == "complete"
    with open_data(target) as archive:
        user = json.loads(archive.read("youtrack/users.jsonl"))
        assert user["email"] == "EMAIL_REDACTED"
    if output:
        assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("output", [None, "custom-evaluation.json"])
def test_cli_evaluation_default_output_and_override(tmp_path, monkeypatch, output):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "cases.jsonl"
    source.write_text(json.dumps({"text": "Email: john@example.test", "expected": [
        {"kind": "EMAIL", "text": "john@example.test"},
    ]}) + "\n")
    args = ["evaluate", str(source)]
    if output:
        args.extend(["--output", output])
    assert cli.main(args) == 0
    target = tmp_path / (output or "output/evaluation.json")
    report = json.loads(target.read_text())
    assert report["cases"] == 1
    assert report["total"] == {"tp": 1, "fp": 0, "fn": 0, "precision": 1, "recall": 1, "f1": 1}
    if output:
        assert not (tmp_path / "output").exists()


def test_cross_service_identity_and_all_originals_unchanged(tmp_path, export, provider):
    before = {p: hashlib.sha256(p.read_bytes()).digest() for p in export.rglob("*") if p.is_file()}
    manifest = execute(tmp_path, export, provider)
    assert manifest["status"] == "complete"
    assert manifest["files_processed"] == 4
    with open_data(tmp_path / "output") as archive:
        jira_user = json.loads(archive.read("jira/users.jsonl"))
        yt_user = json.loads(archive.read("youtrack/users.jsonl"))
        issue = json.loads(archive.read("jira/issues.jsonl"))
        comment = json.loads(archive.read("youtrack/comments.jsonl"))
        assert (
            jira_user["id"]
            == yt_user["id"]
            == issue["fields"]["assignee"]["accountId"]
            == comment["author"]["id"]
        )
        assert issue["id"] == "account-jira-1"
        assert comment["id"] == "1-1"
        assert jira_user["display_name"] == yt_user["fullName"]
        all_text = "\n".join(archive.read(name).decode() for name in archive.namelist())
        for raw in ("Петров", "Petrov", "ivan@example.test", "123-45-67", "7707083893", "1027700132195"):
            assert raw not in all_text
        assert "INN_REDACTED" in all_text
        assert "OGRN_REDACTED" in all_text
    assert before == {p: hashlib.sha256(p.read_bytes()).digest() for p in before}
    shared = read_artifact(tmp_path / "output", "local_manifest.json").decode() + read_artifact(
        tmp_path / "output", "entity_map.jsonl"
    ).decode()
    assert "ivan@example.test" not in shared
    assert str(tmp_path) not in shared


def test_repeat_uses_cache_and_preserves_output(tmp_path, export, provider):
    execute(tmp_path, export, provider)
    initial_calls = provider.calls
    repeat = execute(tmp_path, export, provider, "second")
    assert repeat["status"] == "complete"
    assert provider.calls == initial_calls
    assert repeat["llm_cache_hits"] > 0
    with (
        open_data(tmp_path / "output") as a,
        open_data(tmp_path / "second") as b,
    ):
        assert {n: a.read(n) for n in a.namelist()} == {n: b.read(n) for n in b.namelist()}


def test_unknown_broken_and_original_not_passed_through(tmp_path, export, provider):
    (export / "picture.png").write_bytes(b"PII IN UNCHECKED IMAGE")
    (export / "broken.json").write_text('{"email": "secret@example.test"')
    manifest = execute(tmp_path, export, provider)
    assert manifest["status"] == "partial"
    assert manifest["files_excluded"] == 2
    assert sorted(p.name for p in (tmp_path / "output").iterdir()) == ["input_full.zip", "input_share.zip"]
    with open_data(tmp_path / "output") as archive:
        assert "picture.png" not in archive.namelist()
        assert "broken.json" not in archive.namelist()
    assert "secret@example.test" not in read_artifact(tmp_path / "output", "report.json").decode()


@pytest.mark.parametrize("malformed", [True, False])
def test_bad_model_schema_blocks_output_and_invented_names_are_ignored(tmp_path, export, malformed):
    class BadResponse:
        identity = "test:bad"
        uses_llm = True

        def extract(self, text, *, prompt=""):
            if malformed:
                return {"entities": "invalid"}
            return {"entities": [{"kind": "PERSON", "text": "not-in-input",
                                  "canonical": "Invented Name", "confidence": "high"}]}

    manifest = execute(tmp_path, export, BadResponse())
    assert manifest["status"] == ("failed" if malformed else "complete")
    assert (tmp_path / "output" / "input_full.zip").exists()
    assert (tmp_path / "output" / "input_share.zip").exists() == (not malformed)
    if not malformed:
        assert manifest["ignored_model_suggestions"] > 0


def test_zip_slip_is_rejected(tmp_path, provider):
    archive_path = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("../../escape.txt", "secret")
    manifest = execute(tmp_path, archive_path, provider)
    assert manifest["status"] == "failed"
    assert not (tmp_path / "escape.txt").exists()
    assert sorted(p.name for p in (tmp_path / "output").iterdir()) == ["bad_full.zip"]


def test_output_cannot_be_inside_input_or_overwrite(tmp_path, export, provider):
    with pytest.raises(AnonError, match="outside the input"):
        run(export, export / "out", tmp_path / "state", provider)
    execute(tmp_path, export, provider)
    with pytest.raises(AnonError, match="already exists"):
        execute(tmp_path, export, provider)


def test_rules_mode_always_reports_partial(tmp_path, export):
    assert execute(tmp_path, export, RulesProvider())["status"] == "partial"


def test_csv_encoding_escaped_json_and_filename_links(tmp_path, provider):
    root = tmp_path / "input"
    root.mkdir()
    (root / "Иван Петров.md").write_text("Иван Петров\nEmail: ivan@example.test", encoding="utf-8")
    (root / "files.jsonl").write_text(
        json.dumps({"archive_path": "Иван Петров.md", "name": "Иван Петров.md"}) + "\n"
    )
    (root / "data.csv").write_bytes('text;email\n"Иван Петров; привет";ivan@example.test\n'.encode("cp1251"))
    assert execute(tmp_path, root, provider)["status"] == "complete"
    with open_data(tmp_path / "output") as archive:
        row = json.loads(archive.read("files.jsonl"))
        assert row["archive_path"] in archive.namelist()
        assert "PERSON_NAME_" in row["archive_path"]
        assert "ivan@example.test" not in archive.read("data.csv").decode()
        assert "Петров" not in archive.read("data.csv").decode()


def test_identity_references_are_idempotent(tmp_path, export, provider):
    execute(tmp_path, export, provider)
    root = tmp_path / "masked"
    with open_data(tmp_path / "output") as archive:
        archive.extractall(root)
    (root / "jira" / "ref.json").write_text('{"user_id":"USER_ID_912345678901","issue_id":"12345"}')
    manifest = execute(tmp_path, root, provider, "second")
    assert manifest["status"] == "complete"
    with open_data(tmp_path / "second") as archive:
        assert json.loads(archive.read("jira/ref.json"))["user_id"] == "USER_ID_912345678901"


def test_root_archive_source_inferred_from_catalog(tmp_path, provider):
    source = tmp_path / "export.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr(
            "users.jsonl",
            json.dumps(
                {
                    "source": "jira",
                    "id": "user-1",
                    "display_name": "Иван Петров",
                    "email": "ivan@example.test",
                }
            )
            + "\n",
        )
        archive.writestr(
            "issues.jsonl",
            json.dumps({"id": "task-1", "assignee": {"accountId": "user-1", "displayName": "Иван Петров"}})
            + "\n",
        )
    assert execute(tmp_path, source, provider)["status"] == "complete"
    with open_data(tmp_path / "output") as archive:
        user = json.loads(archive.read("users.jsonl"))
        issue = json.loads(archive.read("issues.jsonl"))
        assert user["id"] == issue["assignee"]["accountId"]


def test_adf_mention_points_at_roster_user(tmp_path, export, provider):
    (export / "jira" / "adf.json").write_text(
        json.dumps(
            {"type": "mention", "attrs": {"id": "account-jira-1", "text": "@Иван Петров"}}, ensure_ascii=False
        )
    )
    assert execute(tmp_path, export, provider)["status"] == "complete"
    with open_data(tmp_path / "output") as archive:
        user = json.loads(archive.read("jira/users.jsonl"))
        mention = json.loads(archive.read("jira/adf.json"))
        assert mention["attrs"]["id"] == user["id"]
        assert "Петров" not in mention["attrs"]["text"]


def test_multiline_name_crosses_text_buffer_boundary(tmp_path, export, provider):
    text = "a " * 32250 + "Иван\nПетров\n" + "tail " * 300
    (export / "large.txt").write_text(text, encoding="utf-8")
    assert execute(tmp_path, export, provider)["status"] == "complete"
    with open_data(tmp_path / "output") as archive:
        masked = archive.read("large.txt").decode()
        assert "Иван" not in masked
        assert "Петров" not in masked
        assert masked.startswith("a " * 32250)


def test_explicit_aliases_use_the_profile_token(tmp_path, export, provider):
    aliases = tmp_path / "aliases.json"
    aliases.write_text(
        json.dumps(
            [
                {
                    "kind": "PERSON",
                    "canonical": "Иван Петров",
                    "seed": "петров",
                    "values": ["Иван Петров", "Петрову"],
                }
            ],
            ensure_ascii=False,
        )
    )
    (export / "note.txt").write_text("Петрову", encoding="utf-8")
    manifest = run(
        export, tmp_path / "output", tmp_path / "state", provider, aliases=aliases, progress=lambda _: None
    )
    assert manifest["status"] == "complete"
    with open_data(tmp_path / "output") as archive:
        user = json.loads(archive.read("jira/users.jsonl"))
        assert archive.read("note.txt").decode() == user["display_name"]
