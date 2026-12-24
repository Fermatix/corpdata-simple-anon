import hashlib
import json
import os
import sqlite3
import tarfile
import zipfile

import pytest
from tools.bundles import open_data, read_artifact

from corpdata_simple_anon.entities import AnonError
from corpdata_simple_anon.packages import publish_packages
from corpdata_simple_anon.runner import run


@pytest.mark.parametrize("kind", ["directory", "zip", "tar.gz", "file"])
def test_named_packages_keep_private_data_separate(tmp_path, export, provider, kind):
    original = {p.relative_to(export).as_posix(): p.read_bytes() for p in export.rglob("*") if p.is_file()}
    if kind == "directory":
        source = export.rename(tmp_path / "team.export.v2")
        stem = source.name
    elif kind == "file":
        source = tmp_path / "team.export.v2.jsonl"
        source.write_bytes(original["youtrack/users.jsonl"])
        stem = "team.export.v2"
    else:
        source = tmp_path / ("team.export.v2." + kind)
        if kind == "zip":
            with zipfile.ZipFile(source, "w") as archive:
                for name, value in original.items():
                    archive.writestr(name, value)
        else:
            with tarfile.open(source, "w:gz") as archive:
                for name in original:
                    archive.add(export / name, arcname=name)
        stem = "team.export.v2"
    output = tmp_path / "output"
    manifest = run(source, output, tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "complete"
    assert manifest["data_archive"] == stem + "_anonymized.zip"
    assert manifest["share_archive"] == stem + "_share.zip"
    assert manifest["full_archive"] == stem + "_full.zip"
    assert sorted(p.name for p in output.iterdir()) == [stem + "_full.zip", stem + "_share.zip"]
    with zipfile.ZipFile(output / manifest["share_archive"]) as shared:
        assert shared.testzip() is None
        assert shared.namelist() == [stem + "_anonymized.zip", "entity_map.jsonl"]
        data = shared.read(stem + "_anonymized.zip")
        public_map = shared.read("entity_map.jsonl")
        assert public_map
        assert all(raw not in public_map for raw in (b"example.test", b"compat-", b"account-jira-1"))
        assert hashlib.sha256(data).hexdigest() == manifest["archive_sha256"]
    with open_data(output) as cleaned:
        assert cleaned.testzip() is None
        assert set(cleaned.namelist()) == (set(original) if kind != "file" else {source.name})
    with zipfile.ZipFile(output / manifest["full_archive"]) as full:
        assert full.testzip() is None
        assert full.read("result/" + stem + "_anonymized.zip") == data
        assert full.read("result/entity_map.jsonl") == public_map
        assert "result/report.html" in full.namelist()
        assert json.loads(full.read("result/local_manifest.json")) == manifest
        assert "state/run.lock" not in full.namelist()
        if kind == "directory":
            for name, value in original.items():
                assert full.read("input/" + name) == value
        else:
            assert full.read("input/" + source.name) == source.read_bytes()
            if kind in {"zip", "tar.gz"}:
                assert full.getinfo("input/" + source.name).compress_type == zipfile.ZIP_STORED
        snapshot = tmp_path / "snapshot.sqlite3"
        snapshot.write_bytes(full.read("state/mapping.sqlite3"))
    with sqlite3.connect(snapshot) as saved, sqlite3.connect(tmp_path / "state/mapping.sqlite3") as current:
        assert saved.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        for table in ("meta", "entities", "accounts", "aliases", "cache", "output_paths"):
            assert saved.execute("SELECT * FROM " + table).fetchall() == current.execute(
                "SELECT * FROM " + table
            ).fetchall()
        assert saved.execute("SELECT count(*) FROM cache").fetchone()[0] > 0
    if os.name == "posix":
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in output.iterdir())


def test_output_directory_accepts_different_sources_and_rejects_repeated_names(tmp_path, provider):
    output = tmp_path / "output"
    output.mkdir()
    marker = output / "keep.txt"
    marker.write_text("existing file")
    for name in ("first", "second"):
        source = tmp_path / (name + ".txt")
        source.write_text("John Smith john@example.test")
        assert run(source, output, tmp_path / "state", provider, progress=lambda _: None)["status"] == "complete"
    before = {p.name: p.read_bytes() for p in output.iterdir()}
    calls = provider.calls
    with pytest.raises(AnonError, match="already exists"):
        run(source, output, tmp_path / "state", provider)
    assert provider.calls == calls
    assert {p.name: p.read_bytes() for p in output.iterdir()} == before
    assert sorted(before) == ["first_full.zip", "first_share.zip", "keep.txt", "second_full.zip", "second_share.zip"]


def test_failed_run_keeps_private_diagnostics_without_a_share_package(tmp_path, provider):
    source = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("../escaped.txt", "private text")
    output = tmp_path / "output"
    manifest = run(source, output, tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "failed"
    assert not manifest["share_archive"] and not manifest["data_archive"]
    assert [p.name for p in output.iterdir()] == ["unsafe_full.zip"]
    assert json.loads(read_artifact(output, "report.json"))["error"] == "Unsafe archive member path"
    with zipfile.ZipFile(output / "unsafe_full.zip") as archive:
        assert archive.read("input/unsafe.zip") == source.read_bytes()
        assert "state/mapping.sqlite3" in archive.namelist()
        assert not any(name.endswith("_anonymized.zip") for name in archive.namelist())


def test_publication_rolls_back_its_own_files_on_a_name_collision(tmp_path):
    packages, output = tmp_path / "packages", tmp_path / "output"
    packages.mkdir()
    output.mkdir()
    (packages / "example_full.zip").write_bytes(b"new private data")
    (packages / "example_share.zip").write_bytes(b"new shared data")
    (output / "example_share.zip").write_bytes(b"existing shared data")
    with pytest.raises(AnonError, match="already exists"):
        publish_packages(packages, output)
    assert [p.name for p in output.iterdir()] == ["example_share.zip"]
    assert (output / "example_share.zip").read_bytes() == b"existing shared data"


def test_private_package_does_not_follow_input_symlinks(tmp_path, provider):
    source = tmp_path / "export"
    source.mkdir()
    (source / "note.txt").write_text("John Smith")
    outside = tmp_path / "outside.txt"
    outside.write_text("unrelated private data")
    try:
        (source / "link.txt").symlink_to(outside)
    except OSError:
        pytest.skip("Symlinks are unavailable")
    output = tmp_path / "output"
    manifest = run(source, output, tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "partial"
    with zipfile.ZipFile(output / manifest["full_archive"]) as archive:
        assert "input/note.txt" in archive.namelist()
        assert "input/link.txt" not in archive.namelist()
        assert "input/outside.txt" not in archive.namelist()
