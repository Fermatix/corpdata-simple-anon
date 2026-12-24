from __future__ import annotations

import zipfile
from contextlib import contextmanager
from pathlib import Path


def share_path(output: Path) -> Path:
    paths = list(output.glob("*_share.zip")) or list(output.glob("anonymized*.zip"))
    if len(paths) != 1:
        raise ValueError("Expected exactly one share archive")
    return paths[0]


@contextmanager
def open_data(output: Path):
    path = share_path(output) if output.is_dir() else output
    with zipfile.ZipFile(path) as package:
        names = [name for name in package.namelist() if name.endswith("_anonymized.zip")]
        if names and "entity_map.jsonl" in package.namelist():
            if len(names) != 1:
                raise ValueError("Expected exactly one anonymized data archive")
            with package.open(names[0]) as stream, zipfile.ZipFile(stream) as archive:
                yield archive
        else:
            yield package


def read_artifact(output: Path, name: str) -> bytes:
    if (output / name).is_file():
        return (output / name).read_bytes()
    if name == "entity_map.jsonl":
        with zipfile.ZipFile(share_path(output)) as archive:
            return archive.read(name)
    [path] = output.glob("*_full.zip")
    with zipfile.ZipFile(path) as archive:
        return archive.read("result/" + name)
