from __future__ import annotations

import os
import tarfile
import zipfile
from pathlib import Path

from .entities import AnonError
from .inputs import COPY_BLOCK, FileResult, ZipMember, safe_member


def source_stem(source: Path) -> str:
    if source.is_dir():
        return source.name
    name = source.name
    for suffix in (".tar.gz", ".tgz", ".zip", ".tar"):
        if name.lower().endswith(suffix):
            return name[:-len(suffix)] or "export"
    return source.stem or "export"


def add_tree(archive: zipfile.ZipFile, root: Path, prefix: str):
    for current, directories, files in os.walk(root, followlinks=False):
        directories[:] = sorted(name for name in directories if not (Path(current) / name).is_symlink())
        for name in sorted(files):
            path = Path(current) / name
            if path.is_file() and not path.is_symlink():
                archive.write(path, arcname=f"{prefix}/{path.relative_to(root).as_posix()}",
                              compress_type=zipfile.ZIP_STORED if path.suffix == ".zip" else None)


def add_attachments(archive: zipfile.ZipFile, source: Path, files: list[FileResult]):
    pending = {item.path: item for item in files if item.status == "skipped" and item.reason == "attachment_payload"}
    if not pending:
        return

    def write(item, stream):
        info = zipfile.ZipInfo(item.output_path)
        info.file_size = item.size
        written = 0
        with archive.open(info, "w", force_zip64=True) as target:
            while block := stream.read(COPY_BLOCK):
                written += len(block)
                if written > item.size:
                    raise AnonError("Attachment size does not match its header")
                target.write(block)
        if written != item.size:
            raise AnonError("Attachment size does not match its header")

    if source.is_dir() or all(isinstance(item.source_path, ZipMember) for item in pending.values()):
        for item in pending.values():
            with item.source_path.open("rb") as stream:
                write(item, stream)
        return

    with tarfile.open(source, mode="r|*") as original:
        for member in original:
            name = safe_member(member.name, allow_root=member.isdir())
            if name in pending:
                item = pending.pop(name)
                if not member.isfile() or member.size != item.size:
                    raise AnonError("Attachment does not match the indexed input")
                with original.extractfile(member) as stream:
                    write(item, stream)
            original.members.clear()
            if not pending:
                break
    if pending:
        raise AnonError("Attachment is missing from input archive")


def build_packages(source: Path, artifacts: Path, snapshot: Path, destination: Path, manifest: dict):
    destination.mkdir(mode=0o700)
    shared = manifest.get("share_archive", "")
    if shared:
        with zipfile.ZipFile(destination / shared, "x", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(artifacts / manifest["data_archive"], manifest["data_archive"],
                          compress_type=zipfile.ZIP_STORED)
            archive.write(artifacts / "entity_map.jsonl", "entity_map.jsonl")
    with zipfile.ZipFile(destination / manifest["full_archive"], "x", compression=zipfile.ZIP_DEFLATED) as archive:
        add_tree(archive, artifacts, "result")
        if source.is_dir():
            add_tree(archive, source, "input")
        else:
            archive.write(source, arcname="input/" + source.name,
                          compress_type=zipfile.ZIP_STORED if source.suffix.lower() in {".zip", ".gz", ".tgz"}
                          else None)
        archive.write(snapshot, arcname="state/mapping.sqlite3")
    for path in destination.iterdir():
        os.chmod(path, 0o600)


def publish_packages(packages: Path, output: Path):
    output.mkdir(parents=True, mode=0o700, exist_ok=True)
    published = []
    try:
        for path in sorted(packages.iterdir()):
            target = output / path.name
            os.link(path, target)
            published.append(target)
    except OSError as exc:
        for path in published:
            path.unlink()
        if isinstance(exc, FileExistsError):
            raise AnonError("Output archive already exists; choose a new --output") from None
        raise
