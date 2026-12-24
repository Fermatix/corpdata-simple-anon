import hashlib
import importlib
import json
import zipfile
from pathlib import Path

import pytest

from corpdata_simple_anon.runner import run


@pytest.fixture
def sample_tools(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "tools"))
    return importlib.import_module("youtrack_export")


def native_archive(tmp_path):
    source = tmp_path / "youtrack.zip"
    fixtures = Path(__file__).parent / "fixtures/dataexporter/youtrack"
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(fixtures.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(fixtures).as_posix())
        archive.writestr("attachments/synthetic.bin", b"synthetic attachment")
    return source


def test_native_sample_preserves_original_records_and_omits_binary(tmp_path, sample_tools):
    source = native_archive(tmp_path)
    original_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    target, metadata_path = tmp_path / "slice.zip", tmp_path / "sampling.json"
    metadata = sample_tools.sample_export(source, target, metadata_path, issues=1, articles=1)
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(target) as sampled:
        assert "attachments/synthetic.bin" not in sampled.namelist()
        assert {"users.jsonl", "issues.jsonl", "articles.jsonl", "projects.jsonl"} <= set(sampled.namelist())
        assert sampled.read("users.jsonl") == original.read("users.jsonl")
        for name, info in metadata["files"].items():
            rows = original.read(name).splitlines(keepends=True)
            assert sampled.read(name) == b"".join(rows[number - 1] for number in info["source_record_numbers"])
            assert hashlib.sha256(sampled.read(name)).hexdigest() == info["sample_sha256"]
        assert len(sampled.read("issues.jsonl").splitlines()) == 1
    assert metadata["attachment_payloads_included"] is False
    assert hashlib.sha256(source.read_bytes()).hexdigest() == original_digest


def test_native_sample_audit_detects_changed_technical_id(tmp_path, sample_tools, provider):
    source = native_archive(tmp_path)
    sampled = tmp_path / "slice.zip"
    sample_tools.sample_export(source, sampled, tmp_path / "sampling.json")
    output = tmp_path / "result"
    run(sampled, output, tmp_path / "state", provider, source="youtrack", progress=lambda _: None)
    audited = sample_tools.audit_export(sampled, output, tmp_path / "audit.json")
    assert audited["passed"], audited["failures_first_200"]
    altered = tmp_path / "altered.zip"
    with zipfile.ZipFile(sampled) as archive, zipfile.ZipFile(altered, "w") as changed:
        for info in archive.infolist():
            data = archive.read(info)
            if info.filename == "issues.jsonl":
                rows = [json.loads(line) for line in data.splitlines()]
                rows[0]["id"] = "unexpected-task-id"
                data = b"".join((json.dumps(row) + "\n").encode() for row in rows)
            changed.writestr(info, data)
    failed = sample_tools.audit_export(altered, output, tmp_path / "failed-audit.json")
    assert not failed["passed"]
    assert failed["counts"]["technical_field_failed"] >= 1
