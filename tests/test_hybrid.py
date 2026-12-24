import json
from zipfile import ZipFile

import pytest
from tools.bundles import open_data, read_artifact
from tools.hybrid_sample import ATTACHMENT, MARKERS, PAYLOAD, RecordingProvider, sample

from corpdata_simple_anon import runner
from corpdata_simple_anon.engine import Engine
from corpdata_simple_anon.entities import AnonError
from corpdata_simple_anon.state import State


def test_first_request_and_published_archive(tmp_path):
    source = sample(tmp_path / "youtrack.zip")
    state = tmp_path / "state"
    expected = None
    for n in range(2):
        output = tmp_path / f"result{n}"
        provider = RecordingProvider()
        manifest = runner.run(source, output, state, provider, source="youtrack")
        assert manifest["status"] == "complete"
        requests = "\n".join(provider.requests)
        assert not any(
            raw in requests for raw in (*MARKERS, "Северный банк", "Маяк Сервис", "raw attachment only", "u1")
        )
        if not n:
            assert "Анны Орловой" in provider.requests[0]
            assert "Анны Орловой" not in provider.requests[-1]
            assert "BANK-123" in requests and "token=SECRET_REDACTED" in requests
            assert manifest["llm_requests_by_phase"] == {"discovery": 1, "review_1": 1}
        with open_data(output) as archive:
            assert archive.read(ATTACHMENT) == PAYLOAD
            data = {name: archive.read(name).decode() for name in archive.namelist() if name != ATTACHMENT}
        joined = "\n".join(data.values()) + read_artifact(output, "entity_map.jsonl").decode()
        for raw in (
            *MARKERS,
            "Анны Орловой",
            "Северный банк",
            "Маяк Сервис",
            "ВекторТест",
            "Сосновка",
            "КедрПлюс",
        ):
            assert raw not in joined
        for token in ("PROJECT_", "COMPANY_", "PRODUCT_", "GEO_", "Linux, Москва", "PERSON_NAME_"):
            assert token in joined
        first, second = map(json.loads, data["issues.jsonl"].splitlines())
        comment = json.loads(data["comments.jsonl"])
        project = json.loads(data["projects.jsonl"].splitlines()[0])
        assert project["shortName"] == "BANK" and project["name"] in comment["text"]
        assert "OPS-124 и BANK." in comment["text"]
        assert first["idReadable"] == "BANK-123" and second["idReadable"] == "OPS-124"
        assert "/issue/BANK-123" in first["description"]
        assert first["reporterId"] == comment["authorId"] == json.loads(data["users.jsonl"])["id"]
        assert comment["issueId"] == first["id"] and first["projectId"] == project["id"]
        assert manifest["integrity"]["share_verified"] and manifest["integrity"]["attachments_verified"] == 1
        if n:
            assert data == expected and manifest["llm_cache_hits"] > 0
        expected = data


@pytest.mark.parametrize(
    "text",
    [
        'пароль="synthetic value"',
        "api_key: synthetic",
        "Authorization: Bearer synthetic-123",
        "token=synthetic@example.test",
        "Cookie: auth=synthetic; session=synthetic2",
        "https://tracker.internal/issue/BANK-123?X-Amz-Signature=synthetic&lang=en",
        "postgres://demo:synthetic@10.1.2.3/test",
        "https://usr:synthetic@db.internal/issue/BANK-123",
        "perm:synthetic-demo",
        "github_pat_synthetic999",
        "ghp_synthetic999",
        "sk-synthetic999",
    ],
)
def test_secret_never_learned_or_sent(tmp_path, text):
    with State(tmp_path / "state") as state:
        p = RecordingProvider()
        engine = Engine(state, p, chunk_chars=32)
        engine.discover("details: " + text)
        engine.flush()
        cleaned = engine.clean(text)
        assert "SECRET_REDACTED" in cleaned
        assert "synthetic" not in cleaned + "".join(p.requests)
        assert not state.db.execute("SELECT raw FROM aliases").fetchall()
        assert engine.clean(cleaned) == cleaned
        if "BANK-123" in text:
            assert "BANK-123" in cleaned and ".internal" not in cleaned


def test_no_partial_secrets_in_streaming_discovery_or_review(tmp_path):
    source = tmp_path / "youtrack"
    source.mkdir()
    prefix = "neutral text\n" * 5040
    text = prefix + 'Password="split-secret with spaces"\nBANK-123'
    assert text.index("split-secret") < 65536 < text.index("with spaces")
    (source / "note.txt").write_text(text)
    p = RecordingProvider()
    out = tmp_path / "out"
    assert runner.run(source, out, tmp_path / "state", p)["status"] == "complete"
    assert "split-" not in "".join(p.requests) and "with spaces" not in "".join(p.requests)
    with open_data(out) as archive:
        assert archive.read("note.txt").decode() == prefix + 'Password="SECRET_REDACTED"\nBANK-123'


def test_field_credentials_filenames_and_copies(tmp_path):
    source = tmp_path / "youtrack"
    source.mkdir()
    row = {
        "apiKey": "synthetic-secret",
        "password": "other-pass",
        "токен": "my-secret",
        "cookies": [{"sid": "private-cookie"}],
        "description": "see synthetic-secret, 192.168.3.4, 172.16.0.1, 172.32.0.1",
        "projectKey": "BANK",
        "reporterId": "original-user-999",
    }
    (source / "synthetic-secret.json").write_text(json.dumps(row))
    provider = RecordingProvider()
    out = tmp_path / "output"
    assert runner.run(source, out, tmp_path / "state", provider)["status"] == "complete"
    with open_data(out) as archive:
        result = archive.read("SECRET_REDACTED.json").decode()
    for value in ("synthetic-secret", "other-pass", "my-secret", "private-cookie", "original-user-999"):
        assert value not in result + "".join(provider.requests)
    assert json.loads(result)["description"] == "see SECRET_REDACTED, IP_REDACTED, IP_REDACTED, 172.32.0.1"


def test_project_code_inside_contact_is_not_a_reference(tmp_path):
    source = tmp_path / "youtrack"
    source.mkdir()
    row = {"projectKey": "BANK", "description": "BANK@example.org: BANK and BANK-123"}
    (source / "issues.json").write_text(json.dumps(row))
    p = RecordingProvider()
    out = tmp_path / "out"
    assert runner.run(source, out, tmp_path / "state", p)["status"] == "complete"
    assert "BANK@example.org" not in "".join(p.requests)
    with open_data(out) as archive:
        assert json.loads(archive.read("issues.json"))["description"] == "EMAIL_REDACTED: BANK and BANK-123"


def test_index_observes_new_and_ambiguous_names(tmp_path):
    with State(tmp_path / "state") as state:
        engine = Engine(state, RecordingProvider())
        assert engine.clean("Иван Петров") == "Иван Петров"
        person = state.observe_user("youtrack", "a", "1", "Иван Петров")
        assert engine.clean("Иван  Петров") == state.entity(person)["token"]
        state.observe_user("youtrack", "a", "2", "Иван Петров")
        assert engine.clean("Иван Петров") == "Иван Петров"
        assert state.ambiguous_count() == 1


@pytest.mark.parametrize("fault", ["provider", "share", "secret", "key", "link", "lost", "attachment"])
def test_invalid_run_has_no_share(tmp_path, monkeypatch, fault):
    source = sample(tmp_path / "youtrack.zip")
    provider = RecordingProvider()
    output = tmp_path / "out"
    if fault == "provider":

        def fail(*args, **kwargs):
            raise AnonError("provider unavailable")

        monkeypatch.setattr(provider, "extract", fail)
    elif fault == "share":
        original = runner.build_share

        def corrupt(path, *args):
            original(path, *args)
            with ZipFile(path, "a") as archive:
                archive.writestr("unexpected.txt", "original")

        monkeypatch.setattr(runner, "build_share", corrupt)
    elif fault == "attachment":

        def wrong_bytes(archive, *args):
            archive.writestr(ATTACHMENT, b"x" * len(PAYLOAD))

        monkeypatch.setattr(runner, "add_attachments", wrong_bytes)
    else:
        original = runner.transform_file

        def corrupt(path, target, *args):
            notes = original(path, target, *args)
            if target and target.name == "comments.jsonl":
                row = json.loads(target.read_text())
                if fault == "secret":
                    row["text"] = "password=demo-secret"
                elif fault == "key":
                    row["text"] = row["text"].replace("OPS-124", "OPS-999")
                elif fault == "link":
                    row["issueId"] = "2-1"
                target.write_text("" if fault == "lost" else json.dumps(row) + "\n")
            return notes

        monkeypatch.setattr(runner, "transform_file", corrupt)
    result = runner.run(source, output, tmp_path / "state", provider, source="youtrack")
    assert result["status"] == "failed" and not result["share_archive"]
    assert not list(output.glob("*_share.zip"))
    assert json.loads(read_artifact(output, "report.json"))["error"]
