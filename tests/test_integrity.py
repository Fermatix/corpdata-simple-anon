import io
import json
import tarfile
import zipfile
from contextlib import ExitStack

import pytest

from corpdata_simple_anon.engine import Engine
from corpdata_simple_anon.entities import AnonError
from corpdata_simple_anon.formats import transform_file, visit_records
from corpdata_simple_anon.inputs import FileResult, collect_input
from corpdata_simple_anon.integrity import Integrity
from corpdata_simple_anon.packages import add_attachments
from corpdata_simple_anon.providers import RulesProvider
from corpdata_simple_anon.state import State
from corpdata_simple_anon.structured import scan_users, transform_record


def _lines(rows):
    return "".join(json.dumps(row) + "\n" for row in rows)


@pytest.fixture
def records(tmp_path):
    source = tmp_path / "issues.jsonl"
    source.write_text(
        _lines(
            [
                {
                    "id": "i1",
                    "idReadable": "BANK-1",
                    "project": {"id": "p1", "shortName": "BANK", "name": "Demo Co"},
                    "description": "See BANK at https://tracker.internal/issue/BANK-1 and OPS-88, OPS-88",
                    "author": {"id": "u1", "fullName": "Ivan Testov"},
                    "authorId": "u1",
                    "mentionedUserIds": ["u1", "u2"],
                    "comments": [{"id": "c1", "text": "Original text"}],
                    "links": [{"issues": [{"id": "external-12"}]}],
                },
                {"id": "i2", "idReadable": "OPS-2", "author": {"id": "u2", "fullName": "Maria Testova"}},
            ]
        ),
        encoding="utf-8",
    )
    item = FileResult(source.name, source, output_path=source.name, size=source.stat().st_size)
    target = tmp_path / "out" / item.output_path
    with State(tmp_path / "state") as state:
        engine = Engine(state, RulesProvider())
        visit_records(source, lambda row: scan_users(row, state, "youtrack", "n", "issues"))
        state.resolve_users()
        checker = Integrity(tmp_path)
        checker.inventory([item], "youtrack")
        transform_file(
            source, target, engine.clean, lambda row: transform_record(row, engine, "youtrack", "n", "issues")
        )
        yield checker, item, target, engine


def _check(records):
    checker, item, target, engine = records
    checker.verify_file(item, target, engine, "youtrack", "n", "issues")
    item.status = "processed"


def test_checks_against_resolved_users_preserve_external_links(records):
    checker, item, target, engine = records
    counts = engine.replacements.copy()
    _check(records)
    assert engine.replacements == counts
    assert checker.summary["youtrack_records"] == 2
    assert checker.summary["youtrack_user_links"] == 5
    assert checker.summary["youtrack_keys"] > 0
    assert "Ivan Testov" not in target.read_text(encoding="utf-8")
    assert "external-12" in target.read_text(encoding="utf-8")
    json.dumps(checker.summary)


@pytest.mark.parametrize(
    "defect",
    [
        "drop",
        "duplicate",
        "reorder",
        "comment",
        "field",
        "text",
        "key",
        "count",
        "project",
        "shortName",
        "projectName",
        "external",
        "profile",
        "author",
        "mentions",
        "source",
    ],
)
def test_record_identity_and_edges_not_just_counts(records, defect, monkeypatch):
    _, item, target, engine = records
    rows = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]
    first, second = rows
    if defect == "drop":
        rows.pop()
    elif defect == "duplicate":
        rows[1] = first
    elif defect == "reorder":
        rows.reverse()
    elif defect == "comment":
        first["comments"].clear()
    elif defect == "field":
        del first["idReadable"]
    elif defect == "text":
        first["comments"][0]["text"] = "Changed text"
    elif defect in {"key", "count"}:
        first["description"] = (
            first["description"].replace(" BANK ", " OPS ")
            if defect == "key"
            else (first["description"].replace("OPS-88, ", ""))
        )
        # Even a cleaner which agrees with the broken output is not the key oracle.
        monkeypatch.setattr(engine, "clean", lambda *args, **kwargs: first["description"])
    elif defect == "project":
        first["project"]["id"] = "p2"
    elif defect == "shortName":
        first["project"]["shortName"] = "OPS"
    elif defect == "projectName":
        first["project"]["name"] = "PROJECT_0000000"
    elif defect == "external":
        first["links"][0]["issues"][0]["id"] = "external-13"
    elif defect == "profile":
        first["author"] = second["author"]
    elif defect == "author":
        first["authorId"] = second["author"]["id"]
    elif defect == "mentions":
        first["mentionedUserIds"].reverse()
    elif defect == "source":
        item.source_path.write_bytes(target.read_bytes())
    target.write_text(_lines(rows), encoding="utf-8")
    with pytest.raises(AnonError, match="key changed" if defect in {"key", "count"} else "issues.jsonl"):
        _check(records)


@pytest.mark.parametrize("kind", ["directory", "zip", "tar.gz"])
def test_attachments_checked_against_original_not_archive_crc(tmp_path, kind, monkeypatch):
    name = "issues/BANK-7/files/42/demo.bin"
    payload = bytes(range(256)) * 1041
    source = tmp_path / "input"
    if kind == "directory":
        (source / name).parent.mkdir(parents=True)
        (source / name).write_bytes(payload)
    elif kind == "zip":
        source = source.with_suffix(".zip")
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr(name, payload)
    else:
        source = source.with_suffix(".tar.gz")
        with tarfile.open(source, "w:gz") as archive:
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
    data = tmp_path / "anonymized.zip"
    checker = Integrity(tmp_path)
    with ExitStack() as stack:
        files = collect_input(source, tmp_path / "scratch", stack, source="youtrack")
        files[0].output_path = name
        for cls in (zipfile.ZipExtFile, tarfile.ExFileObject):

            def bounded(stream, size=-1, read=cls.read):
                assert 0 < size <= 1024**2
                return read(stream, size)

            monkeypatch.setattr(cls, "read", bounded)
        checker.inventory(files, "youtrack", source)
        with zipfile.ZipFile(data, "w") as out:
            add_attachments(out, source, files)
    checker.verify_data(data, files)
    assert checker.summary["attachments_verified"] == 1
    assert checker.summary["attachment_bytes"] == len(payload)
    with zipfile.ZipFile(data, "w") as out:
        out.writestr(name, b"X" + payload[1:])
    with pytest.raises(AnonError, match="SHA-256"):
        checker.verify_data(data, files)
    assert not checker.summary["data_verified"]


def test_original_reference_to_renamed_payload_is_not_valid(tmp_path):
    old = "issues/i1/files/demo.bin"
    new = "issues/i1/files/renamed.bin"
    source = tmp_path / "issues.jsonl"
    source.write_text(_lines([{"id": "i1", "attachment_path": old}]), encoding="utf-8")
    item = FileResult(source.name, source, output_path=source.name)
    checker = Integrity(tmp_path)
    checker.inventory([item], "youtrack")
    with State(tmp_path / "state") as state:
        state.add_path(old, new)
        engine = Engine(state, RulesProvider())
        target = tmp_path / "transformed.jsonl"
        target.write_bytes(source.read_bytes())
        with pytest.raises(AnonError, match="stale file reference"):
            checker.verify_file(item, target, engine, "youtrack", "n", "issues")
        target.write_text(_lines([{"id": "i1", "attachment_path": new}]), encoding="utf-8")
        checker.verify_file(item, target, engine, "youtrack", "n", "issues")


def test_path_defined_link_owner_is_part_of_the_graph(tmp_path):
    source = tmp_path / "issues.jsonl"
    source.write_text(_lines([{"id": "i1"}]), encoding="utf-8")
    original = "issues/i1/links/link-3/issues.jsonl"
    item = FileResult(original, source, output_path=original.replace("link-3", "link-4"))
    checker = Integrity(tmp_path)
    checker.inventory([item], "youtrack")
    with State(tmp_path / "state") as state:
        checker.verify_file(item, source, Engine(state, RulesProvider()), "youtrack", "n", "issues")
    item.status = "processed"
    data = tmp_path / "anonymized.zip"
    with zipfile.ZipFile(data, "w") as archive:
        archive.write(source, item.output_path)
    with pytest.raises(AnonError, match="parent path"):
        checker.verify_data(data, [item])


def test_numeric_youtrack_owner_survives_alias_in_filename_and_reference(tmp_path):
    from corpdata_simple_anon.entities import Mention
    from corpdata_simple_anon.runner import clean_member_path

    with State(tmp_path / "state") as state:
        token = state.learn(Mention("GEO", "2345", "2345"))
        engine = Engine(state, RulesProvider())
        original = "youtrack/articles/12-2345/links/34-2345/2345.txt"
        expected = f"youtrack/articles/12-2345/links/34-2345/{token}.txt"
        assert clean_member_path(original, engine, "youtrack") == expected
        assert clean_member_path("notes/2345.txt", engine, "generic") == f"notes/{token}.txt"
        state.add_path(original, expected)
        assert engine.clean(original) == expected


@pytest.mark.parametrize("defect", ["duplicate", "missing", "changed", "extra", "broken", "unverified"])
def test_verified_output_not_current_worktree(records, tmp_path, defect):
    checker, item, target, _ = records
    if defect != "unverified":
        _check(records)
    item.status = "processed"
    data = tmp_path / "anonymized.zip"
    if defect == "changed":
        target.write_bytes(target.read_bytes().replace(b"BANK-1", b"BANK-2"))
    with zipfile.ZipFile(data, "w") as out:
        if defect != "missing":
            out.write(target, item.path)
        if defect == "duplicate":
            with pytest.warns(UserWarning):
                out.write(target, item.path)
        if defect == "extra":
            out.writestr("original.txt", "private")
    if defect == "broken":
        data.write_bytes(b"not a zip")
    with pytest.raises(AnonError, match="data ZIP"):
        checker.verify_data(data, [item])


@pytest.mark.parametrize("defect", ["map", "data", "extra", "none"])
def test_verify_actual_share_bytes(records, tmp_path, defect):
    checker, item, target, _ = records
    _check(records)
    data, share, public = (tmp_path / name for name in ("anonymized.zip", "share.zip", "entity_map.jsonl"))
    public.write_bytes(b"{}\n")
    with zipfile.ZipFile(data, "w") as archive:
        archive.write(target, item.path)
    checker.verify_data(data, [item])
    if defect == "data":
        with zipfile.ZipFile(data, "a") as archive:
            archive.writestr("new.txt", "added after verification")
    with zipfile.ZipFile(share, "w") as archive:
        archive.write(data, data.name)
        archive.writestr(public.name, b"[]\n" if defect == "map" else public.read_bytes())
        if defect == "extra":
            archive.writestr("private.sqlite", b"private")
    if defect == "none":
        checker.verify_share(share, data, public)
        assert checker.summary["share_verified"] and checker.summary["data_verified"]
    else:
        with pytest.raises(AnonError, match="share ZIP"):
            checker.verify_share(share, data, public)


def test_generic_partial_output(tmp_path):
    files = [FileResult("test.bin", tmp_path / "test.bin", "excluded", "unsupported_format")]
    checker = Integrity(tmp_path)
    checker.inventory(files, "generic")
    data = tmp_path / "partial.zip"
    with zipfile.ZipFile(data, "w"):
        pass
    checker.verify_data(data, files)
    assert checker.summary["data_verified"]


@pytest.mark.parametrize("suffix", [".json", ".ndjson", ".csv", ".tsv", ".txt"])
def test_other_record_formats_and_text_across_chunk_boundary(tmp_path, suffix):
    source = tmp_path / ("note" + suffix)
    text = "a " * 32767 + "BANK-123"
    if suffix in (".csv", ".tsv"):
        sep = "," if suffix == ".csv" else "\t"
        text = f"id{sep}text\n11{sep}{text}\n"
    elif suffix != ".txt":
        text = json.dumps([{"id": "1", "text": text}])
    source.write_text(text, encoding="utf-8")
    target = tmp_path / ("out" + suffix)
    item = FileResult(source.name, source, output_path=source.name, size=source.stat().st_size)
    checker = Integrity(tmp_path)
    checker.inventory([item], "youtrack")
    with State(tmp_path / "state") as state:
        engine = Engine(state, RulesProvider())
        target.write_text(text, encoding="utf-8")
        checker.verify_file(item, target, engine, "youtrack", "n", "note")
        target.write_text(text.replace("BANK-123", "BANK-124"), encoding="utf-8")
        with pytest.raises(AnonError, match="key changed"):
            checker.verify_file(item, target, engine, "youtrack", "n", "note")


@pytest.mark.parametrize("filename", ["body.txt", "articles.jsonl"])
def test_generated_suffix_and_real_references_are_checked_in_order(tmp_path, filename):
    from corpdata_simple_anon.entities import Mention

    with State(tmp_path / "state") as state:
        token = state.learn(Mention("PROJECT", "sampleboard", "sampleboard"))
        state.project_keys.add("PROJECT_99")
        engine = Engine(state, RulesProvider())
        raw = f"sampleboard-1 PROJECT_99-2 EXT-8 {token}-1"
        expected = f"{token}-1 PROJECT_99-2 EXT-8 {token}-1"
        encode = (lambda text: _lines([{"content": text}])) if filename.endswith(".jsonl") else str
        source, target = tmp_path / filename, tmp_path / ("clean-" + filename)
        source.write_text(encode(raw))
        item = FileResult(filename, source, output_path=filename)
        checker = Integrity(tmp_path)
        checker.inventory([item], "youtrack")
        target.write_text(encode(expected))
        checker.verify_file(item, target, engine, "youtrack", "n", "articles")
        for broken in (expected + f" {token}-1", expected.replace("EXT-8", "EXT-9"),
                       expected.replace("PROJECT_99-2 EXT-8", "EXT-8 PROJECT_99-2"),
                       expected.removesuffix(f" {token}-1")):
            target.write_text(encode(broken))
            with pytest.raises(AnonError, match="key changed"):
                checker.verify_file(item, target, engine, "youtrack", "n", "articles")


def test_contract_number_and_issue_key_with_same_spelling(tmp_path):
    with State(tmp_path / "state") as state:
        state.project_keys.add("BANK")
        engine = Engine(state, RulesProvider())
        raw = "Договор № DEMO-42, see DEMO-42. Contract #BANK-2, see BANK-2."
        actual = engine.clean(raw)
        assert actual.startswith("Договор № DOC_ID_") and actual.endswith(", see DEMO-42. Contract #BANK-2, see BANK-2.")
        source, target = tmp_path / "source.txt", tmp_path / "target.txt"
        source.write_text(raw)
        target.write_text(actual)
        item = FileResult("source.txt", source, output_path="target.txt")
        checker = Integrity(tmp_path)
        checker.inventory([item], "youtrack")
        checker.verify_file(item, target, engine, "youtrack", "n", "text")


def test_cleaner_cannot_overwrite_tail_of_a_real_issue_key(tmp_path, monkeypatch):
    with State(tmp_path / "state") as state:
        engine = Engine(state, RulesProvider())
        monkeypatch.setattr(engine, "spans", lambda text: [(4, 7, "HANDLE_9", "HANDLE")])
        source, target = tmp_path / "source.txt", tmp_path / "target.txt"
        source.write_text("EXT-123-1")
        target.write_text("EXT-HANDLE_9-1")
        item = FileResult("source.txt", source, output_path="target.txt")
        checker = Integrity(tmp_path)
        checker.inventory([item], "youtrack")
        with pytest.raises(AnonError, match="key changed"):
            checker.verify_file(item, target, engine, "youtrack", "n", "text")
