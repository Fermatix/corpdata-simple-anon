import io
import json
import shutil
import stat
import tarfile
import zipfile
from contextlib import ExitStack
from pathlib import Path

import pytest
from tools.bundles import open_data, read_artifact

from corpdata_simple_anon.entities import AnonError
from corpdata_simple_anon.formats import read_json, visit_records
from corpdata_simple_anon.inputs import ZipMember, collect_input
from corpdata_simple_anon.runner import run

FIXTURES = Path(__file__).parent / "fixtures/dataexporter"
PAYLOADS = {
    "jira": ["attachments/1-script.bat", "attachments/2-nested.zip", "attachments/3-records.jsonl"],
    "youtrack": ["issues/1/files/2/script.bat", "issues/1/files/3/nested.zip",
                 "articles/4/files/5/document.jsonl", "issues/1/files/6/note.txt",
                 "issues/1/files/7/telegram.png", "articles/4/files/8/jira.jsonl",
                 "issues/1/files/9/figma.jsonl", "issues/1/files/10/payload"],
    "mattermost": ["files/f1/script.bat", "files/f2/nested.zip", "files/f3/data.jsonl",
                   "files/f4/document.jsonl", "emoji/e1.png"],
    "trello": ["boards/b1/attachments/c1/a1/script.bat", "boards/b1/attachments/c1/a2/nested.zip",
               "boards/b1/attachments/c1/a3/data.jsonl"],
    "confluence": ["attachments/a1/files/1/script.bat", "attachments/a1/files/2/nested.zip",
                   "attachments/a1/files/3/data.jsonl", "pages/1/embedded/image",
                   "pages/1/versions/2/embedded/comments/image", "spaces/1/icon"],
    "figma": ["files/K/png/1.png", "files/K/svg/1.svg", "files/K/pdf/1.pdf",
              "files/K/fills/image", "files/K/thumbnail"],
}
PRIVATE_PAYLOAD = b'PAYLOAD_MUST_BE_SKIPPED john@example.test {"not": "an export record"}'


@pytest.mark.parametrize("service", PAYLOADS)
@pytest.mark.parametrize("kind", ["directory", "zip", "tar.gz"])
def test_exporter_payloads_are_copied_unchanged_while_metadata_is_processed(
    tmp_path, monkeypatch, provider, service, kind,
):
    root = tmp_path / "input" / service
    shutil.copytree(FIXTURES / service, root)
    original_names = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    for name in PAYLOADS[service]:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(PRIVATE_PAYLOAD)
    payload_names = {service + "/" + name for name in PAYLOADS[service]}
    payload_reads = []
    copying = False

    def progress(message):
        nonlocal copying
        if message == "Copying attachment payloads unchanged.":
            copying = True

    source = root.parent
    if kind == "zip":
        source = tmp_path / "export.zip"
        with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in root.rglob("*"):
                if path.is_file():
                    archive.write(path, service + "/" + path.relative_to(root).as_posix())
        original_open = zipfile.ZipFile.open

        def guarded_open(archive, name, *args, **kwargs):
            member_name = name.filename if isinstance(name, zipfile.ZipInfo) else name
            if Path(archive.filename or "") == source and member_name in payload_names:
                payload_reads.append((copying, member_name))
            return original_open(archive, name, *args, **kwargs)

        monkeypatch.setattr(zipfile.ZipFile, "open", guarded_open)
    elif kind == "tar.gz":
        source = tmp_path / "export.tar.gz"
        with tarfile.open(source, "w:gz") as archive:
            archive.add(root, arcname=service)
        original_tar_extract = tarfile.TarFile.extractfile

        def guarded_extract(archive, member):
            if member.name in payload_names:
                payload_reads.append((copying, member.name))
            return original_tar_extract(archive, member)

        monkeypatch.setattr(tarfile.TarFile, "extractfile", guarded_extract)
    original_extract = provider.extract

    def checked_extract(text, *, prompt=""):
        assert "PAYLOAD_MUST_BE_SKIPPED" not in text
        return original_extract(text, prompt=prompt)

    monkeypatch.setattr(provider, "extract", checked_extract)
    output = tmp_path / "output"
    manifest = run(source, output, tmp_path / "state", provider, progress=progress)
    assert manifest["status"] == "complete"
    assert manifest["attachment_policy"] == "copy_unchanged"
    assert manifest["files_processed"] == len(original_names)
    assert manifest["files_skipped"] == len(PAYLOADS[service])
    assert manifest["files_excluded"] == 0
    assert manifest["attachment_bytes_skipped"] == len(PAYLOADS[service]) * len(PRIVATE_PAYLOAD)
    with open_data(output) as archive:
        assert archive.testzip() is None
        assert set(archive.namelist()) == {service + "/" + name for name in original_names} | payload_names
        for name in archive.namelist():
            if name in payload_names:
                assert archive.read(name) == PRIVATE_PAYLOAD
                assert archive.getinfo(name).compress_type == zipfile.ZIP_STORED
            else:
                assert b"PAYLOAD_MUST_BE_SKIPPED" not in archive.read(name)
    assert copying
    if kind != "directory":
        assert sorted(payload_reads) == sorted((phase, name) for phase in (False, True) for name in payload_names)
    report = json.loads(read_artifact(output, "report.json"))
    skipped = [row for row in report["files"] if row["status"] == "skipped"]
    assert len(skipped) == len(PAYLOADS[service])
    assert all(row["reason"] == "attachment_payload" for row in skipped)
    assert {row["output_path"] for row in skipped} == payload_names


def test_zip_records_stream_without_extracting_the_input(tmp_path, monkeypatch):
    source = tmp_path / "youtrack.zip"
    rows = [{"id": str(index), "email": "john@example.test"} for index in range(1000)]
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("issues.jsonl", "".join(json.dumps(row) + "\n" for row in rows))
        archive.writestr("issues/1/files/2/nested.zip", PRIVATE_PAYLOAD)
    original_read = zipfile.ZipExtFile.read

    def bounded_read(stream, size=-1):
        assert 0 <= size <= 65536
        return original_read(stream, size)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", bounded_read)
    scratch = tmp_path / "scratch"
    with ExitStack() as stack:
        files = collect_input(source, scratch, stack)
        data = next(item for item in files if item.path == "issues.jsonl")
        assert isinstance(data.source_path, ZipMember)
        for _ in range(2):
            found = []
            visit_records(data.source_path, found.append)
            assert found == rows
        assert not scratch.exists()


@pytest.mark.parametrize("service", PAYLOADS)
@pytest.mark.parametrize("kind", ["directory", "zip", "tar.gz"])
def test_generic_input_uses_exporter_catalog_to_keep_metadata_and_skip_payloads(tmp_path, service, kind):
    root = tmp_path / "input"
    shutil.copytree(FIXTURES / service, root)
    for name in PAYLOADS[service]:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(PRIVATE_PAYLOAD)
    source = tmp_path / "export.zip"
    if kind == "directory":
        source = root
    elif kind == "zip":
        with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in root.rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(root).as_posix())
    else:
        source = tmp_path / "export.tar.gz"
        with tarfile.open(source, "w:gz") as archive:
            for path in root.rglob("*"):
                if path.is_file():
                    archive.add(path, arcname=path.relative_to(root).as_posix())
    with ExitStack() as stack:
        files = collect_input(source, tmp_path / "scratch", stack)
        assert sum(item.status == "skipped" for item in files) == len(PAYLOADS[service])
        assert all(item.status == "pending" for item in files if item.path not in PAYLOADS[service])


@pytest.mark.parametrize("name", ["issues/1/files/../../../../escape.bat", "../attachments/nested.zip"])
def test_skipped_attachment_paths_still_reject_traversal(tmp_path, name):
    source = tmp_path / "youtrack.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr(name, PRIVATE_PAYLOAD)
    with ExitStack() as stack, pytest.raises(AnonError, match="Unsafe archive member path"):
        collect_input(source, tmp_path / "scratch", stack)


@pytest.mark.parametrize("kind", ["zip", "tar.gz"])
def test_archive_links_are_rejected_even_inside_attachment_directories(tmp_path, kind):
    source = tmp_path / ("youtrack." + kind)
    name = "issues/1/files/2/link"
    if kind == "zip":
        with zipfile.ZipFile(source, "w") as archive:
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, "../../outside")
    else:
        with tarfile.open(source, "w:gz") as archive:
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, "../../outside"
            archive.addfile(info)
    with ExitStack() as stack, pytest.raises(AnonError, match="link or special file"):
        collect_input(source, tmp_path / "scratch", stack)


def test_archive_duplicate_normalized_paths_are_rejected(tmp_path):
    source = tmp_path / "youtrack.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("issues/one.jsonl", "{}\n")
        archive.writestr("issues\\one.jsonl", "{}\n")
    with ExitStack() as stack, pytest.raises(AnonError, match="duplicate paths"):
        collect_input(source, tmp_path / "scratch", stack)


def test_report_json_above_the_old_limit_is_supported(tmp_path):
    source = tmp_path / "report.json"
    source.write_text('{"inventory":"' + "x" * (33 * 1024**2) + '"}', encoding="utf-8")
    with ExitStack() as stack:
        files = collect_input(source, tmp_path / "scratch", stack)
        assert files[0].status == "pending"
    assert len(read_json(source)["inventory"]) == 33 * 1024**2


def test_tar_record_members_are_copied_with_bounded_reads(tmp_path, monkeypatch):
    source = tmp_path / "youtrack.tar"
    with tarfile.open(source, "w") as archive:
        for index in range(3):
            payload = (json.dumps({"id": str(index), "text": "record"}) + "\n").encode()
            info = tarfile.TarInfo(f"issues/{index}/comments.jsonl")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    original_read = tarfile.ExFileObject.read

    def bounded_read(stream, size=-1):
        assert 0 < size <= 1024**2
        return original_read(stream, size)

    monkeypatch.setattr(tarfile.ExFileObject, "read", bounded_read)
    with ExitStack() as stack:
        files = collect_input(source, tmp_path / "scratch", stack)
        assert len(files) == 3
        for index, item in enumerate(files):
            assert json.loads(item.source_path.read_text())["id"] == str(index)


def test_explicit_source_overrides_the_archive_basename(tmp_path):
    source = tmp_path / "jira.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("issues.jsonl", '{}\n')
        archive.writestr("issues/1/files/2/data.jsonl", PRIVATE_PAYLOAD)
    with ExitStack() as stack:
        files = collect_input(source, tmp_path / "scratch", stack, source="youtrack")
        assert [(item.path, item.status) for item in files] == [
            ("issues.jsonl", "pending"), ("issues/1/files/2/data.jsonl", "skipped"),
        ]


def test_tar_archive_accepts_a_root_directory_entry(tmp_path):
    root = tmp_path / "input"
    root.mkdir()
    (root / "note.txt").write_text("Export text", encoding="utf-8")
    source = tmp_path / "export.tar.gz"
    with tarfile.open(source, "w:gz") as archive:
        archive.add(root, arcname=".")
    with ExitStack() as stack:
        files = collect_input(source, tmp_path / "scratch", stack)
        assert [item.path for item in files] == ["note.txt"]
        assert files[0].source_path.read_text() == "Export text"


@pytest.mark.parametrize("kind", ["directory", "zip", "tar.gz"])
def test_attachment_references_follow_anonymized_paths_without_changing_payloads(tmp_path, provider, kind):
    root = tmp_path / "youtrack"
    name = "issues/1/files/2/John Smith.txt"
    payload = root / name
    payload.parent.mkdir(parents=True)
    payload.write_bytes(PRIVATE_PAYLOAD)
    (root / "issues.jsonl").write_text(json.dumps({"id": "1", "attachment_path": name}) + "\n")
    source = root
    if kind == "zip":
        source = tmp_path / "youtrack.zip"
        with zipfile.ZipFile(source, "w") as archive:
            archive.write(root / "issues.jsonl", "issues.jsonl")
            archive.write(payload, name)
    elif kind == "tar.gz":
        source = tmp_path / "youtrack.tar.gz"
        with tarfile.open(source, "w:gz") as archive:
            archive.add(root, arcname=".")
    output = tmp_path / "output"
    manifest = run(source, output, tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "complete"
    with open_data(output) as archive:
        record = json.loads(archive.read("issues.jsonl"))
        renamed = record["attachment_path"]
        assert "John Smith" not in renamed
        assert "PERSON_NAME_" in renamed
        assert archive.read(renamed) == PRIVATE_PAYLOAD
        assert set(archive.namelist()) == {"issues.jsonl", renamed}
    report = json.loads(read_artifact(output, "report.json"))
    [skipped] = [row for row in report["files"] if row["status"] == "skipped"]
    assert skipped["path"] == name
    assert skipped["output_path"] == renamed


@pytest.mark.parametrize("kind", ["zip", "tar.gz"])
def test_large_attachment_copy_uses_bounded_reads(tmp_path, monkeypatch, provider, kind):
    payload = bytes(range(256)) * 12289
    name = "issues/1/files/2/binary.zip"
    source = tmp_path / ("youtrack." + kind)
    if kind == "zip":
        with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(name, payload)
        stream_type = zipfile.ZipExtFile
    else:
        with tarfile.open(source, "w:gz") as archive:
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
        stream_type = tarfile.ExFileObject
    original_read = stream_type.read
    read_sizes = []

    def bounded_read(stream, size=-1):
        assert 0 < size <= 1024**2
        read_sizes.append(size)
        return original_read(stream, size)

    output = tmp_path / "output"
    with monkeypatch.context() as patch:
        patch.setattr(stream_type, "read", bounded_read)
        manifest = run(source, output, tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "complete"
    assert manifest["llm_requests"] == 0
    assert manifest["attachment_bytes_skipped"] == len(payload)
    assert len(read_sizes) >= 5
    with open_data(output) as archive:
        assert archive.testzip() is None
        assert archive.read(name) == payload


def test_attachment_filename_collisions_do_not_publish_a_share_package(tmp_path, provider):
    source = tmp_path / "youtrack.zip"
    with zipfile.ZipFile(source, "w") as archive:
        for filename in ("notes?.txt", "notes*.txt"):
            archive.writestr("issues/1/files/2/" + filename, PRIVATE_PAYLOAD)
    output = tmp_path / "output"
    manifest = run(source, output, tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "failed"
    assert not manifest["share_archive"]
    assert sorted(path.name for path in output.iterdir()) == ["youtrack_full.zip"]
    report = json.loads(read_artifact(output, "report.json"))
    assert "filename collision" in report["error"]
