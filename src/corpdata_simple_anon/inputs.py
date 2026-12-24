from __future__ import annotations

import io
import os
import re
import stat
import tarfile
import zipfile
from contextlib import closing
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

from .entities import AnonError
from .formats import (
    FILE_ERRORS,
    JSON_LIMIT,
    OFFICE_PART_LIMIT,
    OFFICE_SUFFIXES,
    SUPPORTED_SUFFIXES,
    jsonl_rows,
)
from .structured import SOURCES, source_for

DEFAULT_MAX_FILE_MB = 0
COPY_BLOCK = 1024 * 1024
ATTACHMENT_PATTERNS = {
    "jira": r"(?:^|/)attachments/",
    "youtrack": r"(?:^|/)(?:issues|articles)/[^/]+/files/",
    "mattermost": r"(?:^|/)files/|(?:^|/)emoji/(?!emoji\.jsonl$)",
    "trello": r"(?:^|/)boards/[^/]+/attachments/",
    "confluence": r"(?:^|/)attachments/[^/]+/files/|(?:^|/)embedded/|(?:^|/)spaces/[^/]+/icon$",
    "figma": r"(?:^|/)files/[^/]+/(?:(?:png|svg|pdf|fills)/|thumbnail$)",
}


@dataclass(slots=True)
class ZipMember:
    archive: zipfile.ZipFile
    member: zipfile.ZipInfo

    @property
    def suffix(self):
        return PurePosixPath(self.member.filename).suffix

    def stat(self):
        return SimpleNamespace(st_size=self.member.file_size)

    def open(self, mode="r", *, encoding=None, newline=None):
        if mode not in {"r", "rb"}:
            raise ValueError("Archive inputs are read-only")
        stream = self.archive.open(self.member)
        if mode == "rb":
            return stream
        return io.TextIOWrapper(stream, encoding=encoding or "utf-8", newline=newline)

    def read_bytes(self):
        with self.open("rb") as stream:
            return stream.read()


@dataclass(slots=True)
class FileResult:
    path: str
    source_path: Path | ZipMember
    status: str = "pending"
    reason: str = ""
    notes: list[str] = field(default_factory=list)
    output_path: str = ""
    size: int = 0


def safe_member(name: str, *, allow_root=False) -> str:
    name = name.replace("\\", "/")
    path = PurePosixPath(name)
    if not name or "\x00" in name or path.is_absolute() or ".." in path.parts or re.match(r"^[A-Za-z]:", name):
        raise AnonError("Unsafe archive member path")
    relative = str(path)
    if relative == "." and not allow_root:
        raise AnonError("Unsafe archive member path")
    return relative


def classify(item: FileResult, max_file: int, source: str):
    lower = item.path.lower()
    service = source_for(PurePosixPath(item.path).parent.as_posix(), source)
    pattern = ATTACHMENT_PATTERNS.get(service)
    parents = PurePosixPath(lower).parts[:-1]
    figma_data = re.search(
        r"(?:^|/)files/[^/]+/(?:(?:document|meta|history|comments|reactions|components|component_sets|styles|"
        r"dev_resources|renders|svg-renders|pdf-renders|fills)\.jsonl|variables/[^/]+\.jsonl)$", lower,
    )
    confluence_data = re.search(
        r"(?:^|/)attachments/[^/]+/(?:detail|history|comments|comments-history|properties|labels|operations)\.jsonl$",
        lower,
    )
    generic_payload = service == "generic" and (
        bool(re.search(ATTACHMENT_PATTERNS["youtrack"], lower))
        or ("files" in parents and not figma_data)
        or "embedded" in parents
        or ("attachments" in parents and not confluence_data)
        or bool(re.search(r"(?:^|/)emoji/(?!emoji\.jsonl$)", lower))
        or bool(re.search(r"(?:^|/)spaces/[^/]+/icon$", lower))
    )
    if (pattern and re.search(pattern, lower)) or generic_payload:
        item.status, item.reason = "skipped", "attachment_payload"
        return
    suffix = PurePosixPath(lower).suffix
    if max_file and item.size > max_file:
        item.status, item.reason = "excluded", "file_over_size_limit"
    elif suffix not in SUPPORTED_SUFFIXES:
        item.status, item.reason = "excluded", "unsupported_format"
    elif suffix == ".json" and item.size > JSON_LIMIT:
        item.status, item.reason = "excluded", "json_over_64mb_convert_to_jsonl"
    elif suffix in {".xml", ".svg"} and item.size > OFFICE_PART_LIMIT:
        item.status, item.reason = "excluded", "xml_over_32mb"
    elif suffix in OFFICE_SUFFIXES and item.size > 512 * 1024**2:
        item.status, item.reason = "excluded", "office_expanded_over_512mb"


def sorted_files(files):
    return sorted(files, key=lambda item: (
        not item.path.lower().endswith(("users.jsonl", "users.json", "users.csv")), item.path,
    ))


def catalog_source(path, default):
    if default != "generic":
        return default
    found = set()
    try:
        with closing(jsonl_rows(path)) as rows:
            for row in islice(rows, 16):
                if isinstance(row, dict) and isinstance(row.get("source"), str):
                    if row["source"] in SOURCES - {"generic"}:
                        found.add(row["source"])
    except FILE_ERRORS:
        return default
    return next(iter(found)) if len(found) == 1 else default


def inventory(root: Path, max_file: int, source="generic") -> list[FileResult]:
    roster = root / "users.jsonl"
    if source == "generic" and roster.is_file() and not roster.is_symlink():
        source = catalog_source(roster, source)
    result = []
    for current, directories, files in os.walk(root, followlinks=False):
        for dirname in list(directories):
            path = Path(current) / dirname
            if path.is_symlink():
                directories.remove(dirname)
                result.append(FileResult(path.relative_to(root).as_posix(), path, "excluded", "symbolic_link"))
        for name in files:
            path = Path(current) / name
            item = FileResult(path.relative_to(root).as_posix(), path)
            if path.is_symlink() or not path.is_file():
                item.status, item.reason = "excluded", "symbolic_link_or_special_file"
            else:
                item.size = path.stat().st_size
                classify(item, max_file, source)
            result.append(item)
    return sorted_files(result)


def copy_member(opener, target, size):
    target.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with opener() as inp, target.open("xb") as out:
        while block := inp.read(COPY_BLOCK):
            written += len(block)
            if written > size:
                raise AnonError("Archive member size does not match its header")
            out.write(block)
    if written != size:
        raise AnonError("Archive member size does not match its header")


def archive_inventory(source: Path, destination: Path, stack, max_file: int, service="generic"):
    result, seen = [], set()

    def entry(name, size, regular):
        relative = safe_member(name)
        if not regular:
            raise AnonError("Archive contains a link or special file")
        if relative in seen:
            raise AnonError("Archive contains duplicate paths")
        seen.add(relative)
        item = FileResult(relative, destination.joinpath(*PurePosixPath(relative).parts), size=size)
        classify(item, max_file, service)
        result.append(item)
        return item

    if zipfile.is_zipfile(source):
        archive = stack.enter_context(zipfile.ZipFile(source))
        if service == "generic" and "users.jsonl" in archive.NameToInfo:
            roster = archive.getinfo("users.jsonl")
            if not roster.flag_bits & 1 and stat.S_IFMT(roster.external_attr >> 16) in {0, stat.S_IFREG}:
                service = catalog_source(ZipMember(archive, roster), service)
        for info in archive.infolist():
            if info.is_dir():
                safe_member(info.filename, allow_root=True)
                continue
            mode = info.external_attr >> 16
            item = entry(info.filename, info.file_size, stat.S_IFMT(mode) in {0, stat.S_IFREG})
            if item.status not in {"pending", "skipped"}:
                continue
            if info.flag_bits & 1:
                item.status, item.reason = "excluded", "encrypted_archive_member"
            elif item.status == "pending" and PurePosixPath(item.path).suffix.lower() in OFFICE_SUFFIXES | {".pdf"}:
                copy_member(lambda info=info: archive.open(info), item.source_path, info.file_size)
            else:
                item.source_path = ZipMember(archive, info)
    else:
        try:
            with tarfile.open(source, mode="r|*") as archive:
                for member in archive:
                    if member.isdir():
                        safe_member(member.name, allow_root=True)
                    else:
                        item = entry(member.name, member.size, member.isfile())
                        if item.status == "pending":
                            copy_member(lambda: archive.extractfile(member), item.source_path, member.size)
                    archive.members.clear()
            roster = destination / "users.jsonl"
            if service == "generic" and roster.is_file():
                declared = catalog_source(roster, service)
                if declared != service:
                    for item in result:
                        if item.status == "pending":
                            classify(item, max_file, declared)
        except tarfile.ReadError:
            raise AnonError("Input archive is damaged or unsupported") from None
    return sorted_files(result)


def collect_input(path: Path, destination: Path, stack, max_file_mb=DEFAULT_MAX_FILE_MB, source="generic"):
    max_file = max_file_mb * 1024**2
    source = source if source != "generic" else source_for(path.name, source)
    if path.is_dir():
        return inventory(path, max_file, source)
    if path.suffix.lower() in {".zip", ".gz", ".tgz", ".tar"}:
        return archive_inventory(path, destination, stack, max_file, source)
    item = FileResult(path.name, path, size=path.stat().st_size)
    classify(item, max_file, source)
    return [item]
