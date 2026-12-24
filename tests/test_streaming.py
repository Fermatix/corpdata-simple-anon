import csv
import json
import zipfile
from pathlib import Path

import pytest

from corpdata_simple_anon import formats
from corpdata_simple_anon.providers import RulesProvider
from corpdata_simple_anon.runner import run


class GuardedInput:

    def __init__(self, stream):
        self.stream = stream
        self.lines = 0

    def __enter__(self):
        self.stream.__enter__()
        return self

    def __exit__(self, *args):
        return self.stream.__exit__(*args)

    def __iter__(self):
        return self

    def __next__(self):
        value = next(self.stream)
        self.lines += 1
        return value

    def read(self, size=-1):
        assert 0 <= size <= 65536, "Input must not be read as a whole file"
        return self.stream.read(size)

    def readline(self, size=-1):
        assert 0 < size <= formats.RECORD_LIMIT + 1, "JSONL reads need a record limit"
        value = self.stream.readline(size)
        self.lines += bool(value)
        return value

    def readlines(self, *args):
        raise AssertionError("Input must not be collected into a list of lines")


def record_source(tmp_path, suffix):
    source = tmp_path / ("records" + suffix)
    rows = [{"id": str(i), "text": "first line\nsecond line", "email": "john@example.test"}
            for i in range(100)]
    if suffix in {".jsonl", ".ndjson"}:
        with source.open("w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")
    else:
        with source.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0], delimiter="\t" if suffix == ".tsv" else ",")
            writer.writeheader()
            writer.writerows(rows)
    return source, rows


def guard_source(monkeypatch, source):
    opened = []
    original = Path.open

    def guarded_open(path, *args, **kwargs):
        stream = original(path, *args, **kwargs)
        if path == source:
            stream = GuardedInput(stream)
            opened.append(stream)
        return stream

    monkeypatch.setattr(Path, "open", guarded_open)
    return opened


@pytest.mark.parametrize("suffix", [".jsonl", ".ndjson", ".csv", ".tsv"])
def test_roster_reads_records_incrementally(tmp_path, monkeypatch, suffix):
    source, rows = record_source(tmp_path, suffix)
    opened = guard_source(monkeypatch, source)

    class StopAfterFirst(Exception):
        pass

    def first(row):
        assert row == rows[0]
        assert sum(stream.lines for stream in opened) <= 3
        raise StopAfterFirst

    with pytest.raises(StopAfterFirst):
        formats.visit_records(source, first)


@pytest.mark.parametrize("suffix", [".jsonl", ".ndjson", ".csv", ".tsv"])
def test_transform_writes_records_before_reading_the_rest(tmp_path, monkeypatch, suffix):
    source, rows = record_source(tmp_path, suffix)
    output = tmp_path / ("cleaned" + suffix)
    opened = guard_source(monkeypatch, source)
    count = 0

    def clean(row):
        nonlocal count
        if count == 0:
            assert sum(stream.lines for stream in opened) <= 3
        count += 1
        return {**row, "email": "EMAIL_REDACTED"}

    formats.transform_file(source, output, lambda text: text, clean)
    assert count == len(rows)
    cleaned = []
    formats.visit_records(output, cleaned.append)
    assert cleaned == [{**row, "email": "EMAIL_REDACTED"} for row in rows]


@pytest.mark.parametrize("kind", ["file", "directory", "zip"])
def test_explicit_smaller_file_limit_is_still_honored(tmp_path, kind):
    directory = tmp_path / "input"
    directory.mkdir()
    source = directory / "large.txt"
    source.write_bytes(b"x" * (1024**2 + 1))
    if kind == "directory":
        source = directory
    elif kind == "zip":
        archive_path = tmp_path / "input.zip"
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(source, arcname=source.name)
        source = archive_path
    manifest = run(source, tmp_path / "output", tmp_path / "state", RulesProvider(),
                   max_file_mb=1, progress=lambda _: None)
    assert manifest["files_processed"] == 0
    assert manifest["status"] == "partial"
    assert manifest["files_excluded"] == 1
