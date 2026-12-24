"""Pin inputs and verified outputs, then check both layers of the published ZIP."""

from __future__ import annotations

import csv
import hashlib
import re
import stat
import tarfile
import zipfile
import zlib
from contextlib import closing, contextmanager
from itertools import zip_longest
from pathlib import Path

from .entities import EMAIL_RE, TOKEN_RE, AnonError, normalize
from .formats import (
    RECORD_LIMIT,
    TEXT_SUFFIXES,
    csv_dialect,
    encoding_for,
    jsonl_rows,
    read_json,
    text_blocks,
)
from .inputs import ZipMember, safe_member
from .redactions import issue_keys, mask_field
from .structured import (
    DOCUMENT_FIELDS,
    EMAIL_KEYS,
    HANDLE_KEYS,
    NAME_KEYS,
    PERSONAL_FIELDS,
    PHONE_KEYS,
    SOURCES,
    TECHNICAL_KEYS,
    USER_REFS,
    business_kind,
    keyname,
    profile_values,
    secret_field,
    source_for,
)

_RECORDS = {".json", ".jsonl", ".ndjson", ".csv", ".tsv"}
_IDENTIFIERS = TECHNICAL_KEYS | {
    "shortname",
    "articleid",
    "linkid",
    "numberinproject",
    "ringid",
    "created",
    "updated",
    "issueids",
    "articleids",
    "projectids",
    "linkedissueid",
    "targetid",
    "sourceid",
    "issue",
    "article",
    "parent",
    "project",
    "target",
    "links",
    "issues",
    "articles",
}
_PROFILE_IDS = {"id", "ringid", "userid", "accountid", "key"}
_CONTACT = EMAIL_KEYS | PHONE_KEYS | DOCUMENT_FIELDS | PERSONAL_FIELDS.keys()
_OWNER = re.compile(r"(?:^|/)(issues|articles|projects|links)/([^/]+)(?=/)")
_WORD = re.compile(r"\w+")


def _require(condition, reason):
    if not condition:
        raise AnonError("Integrity: " + reason)


@contextmanager
def _checking(stage):
    try:
        yield
    except (
        AnonError,
        OSError,
        EOFError,
        ValueError,
        RuntimeError,
        csv.Error,
        zlib.error,
        tarfile.TarError,
        zipfile.BadZipFile,
    ) as exc:
        reason = str(exc) if isinstance(exc, AnonError) else type(exc).__name__
        raise AnonError(f"{stage}: {reason}") from None


def _fingerprint(stream):
    digest = hashlib.sha256()
    size = 0
    while block := stream.read(65536):
        digest.update(block)
        size += len(block)
    return size, digest.digest()


def _file(path):
    with path.open("rb") as stream:
        return _fingerprint(stream)


def _verify_zip(path, expected):
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        _require(
            len(entries) == len(expected) and set(archive.namelist()) == expected.keys(),
            "missing, extra or duplicate ZIP member",
        )
        for entry in entries:
            name = entry.filename
            _require(
                entry.orig_filename == name == safe_member(name)
                and not entry.is_dir()
                and stat.S_IFMT(entry.external_attr >> 16) in {0, stat.S_IFREG},
                "invalid ZIP member",
            )
            _require(entry.file_size == expected[name][0], f"size mismatch: {name}")
            with archive.open(entry) as stream:
                _require(_fingerprint(stream) == expected[name], f"SHA-256 mismatch: {name}")


def _rows(path, dialect):
    suffix = path.suffix.lower()
    if suffix == ".json":
        yield read_json(path)
    elif dialect is None:
        yield from jsonl_rows(path)
    else:
        csv.field_size_limit(RECORD_LIMIT)
        with path.open(encoding=encoding_for(path), newline="") as stream:
            reader = csv.reader(stream, dialect=dialect)
            fields = next(reader, [])
            yield fields
            for row in reader:
                yield dict(zip(fields, row, strict=True))


def _key_matches(text, project_keys):
    if "@" in text:
        text = EMAIL_RE.sub(lambda match: " " * len(match[0]), text)
    # Keep both kinds in their original order. BANK-1 is one key, not BANK plus BANK-1.
    start = 0
    for issue in issue_keys(text, project_keys):
        if project_keys:
            for word in _WORD.finditer(text, start, issue.start()):
                if word[0] in project_keys:
                    yield word
        yield issue
        start = issue.end()
    if project_keys:
        for word in _WORD.finditer(text, start):
            if word[0] in project_keys:
                yield word


def _keys(text, project_keys):
    return (match[0] for match in _key_matches(text, project_keys))


_NUMBER_SUFFIX = re.compile(r"-\d+(?!\w)")


def _expected_keys(text, engine):
    keys = engine.project_keys
    if _NUMBER_SUFFIX.search(text):
        parts, offset = [], 0
        protected = None
        for start, end, token, _ in engine.spans(text):
            suffix = _NUMBER_SUFFIX.match(text, end)
            if not suffix or not TOKEN_RE.fullmatch(token.lstrip("@")):
                continue
            if protected is None:
                protected = iter(_key_matches(text, keys))
                reference = next(protected, None)
            while reference and reference.end() <= start:
                reference = next(protected, None)
            if not reference or reference.start() >= suffix.end():
                parts.extend((text[offset:start], token))
                offset = end
        if parts:
            text = "".join(parts) + text[offset:]
    return _keys(text, keys)


def _text_keys(path, engine, *, original):
    for block in text_blocks(path, engine.spans if original else None):
        yield from _expected_keys(block, engine) if original else _keys(block, engine.project_keys)


def _compare_keys(before, after):
    count = 0
    for left, right in zip_longest(before, after):
        _require(left == right, "project or issue key changed in text")
        count += 1
    return count


class _Records:
    """Check each edge at its original record, field and list index, not as a global set.

    This also preserves out-of-export references without requiring a destination
    record for them. User edges are checked against the resolved account table.
    """

    def __init__(self, engine, namespace, summary):
        self.engine = engine
        self.namespace = namespace
        self.summary = summary

    def check(self, before, after, src, context, *, profile=None):
        if isinstance(before, list):
            _require(isinstance(after, list) and len(before) == len(after), "array structure changed")
            for left, right in zip(before, after):
                self.check(left, right, src, context)
            return
        if not isinstance(before, dict):
            self._scalar(before, after, src, context, profile)
            return
        _require(isinstance(after, dict) and len(before) == len(after), "object structure changed")
        declared = before.get("source")
        if isinstance(declared, str) and declared in SOURCES:
            src = declared
        identity = profile_values(before, context)
        person = self.engine.state.account(self.namespace + ":" + src, identity[0][0]) if identity else None
        _require(not identity or person, "unknown user profile")
        for key, value in before.items():
            field = keyname(key)
            name = self.engine.clean(key, count=False) if "@" in key or any(c.isspace() for c in key) else key
            _require(name in after, "field missing or renamed")
            actual = after[name]
            if secret_field(key):
                _require(actual == mask_field(value), "secret field structure changed")
            elif not person and isinstance(value, str) and business_kind(before, context, field):
                if value.strip() and not TOKEN_RE.fullmatch(value):
                    kind = business_kind(before, context, field)
                    expected = self.engine.state.db.execute(
                        "SELECT token FROM entities WHERE kind=? AND canonical=?", (kind, normalize(value))
                    ).fetchone()
                    _require(expected and actual == expected[0], "business name mapping changed")
                else:
                    _require(actual == value, "business name changed")
            else:
                if before.get("type") == "mention" and key == "attrs":
                    field = "user"
                self.check(value, actual, src, field, profile=person)

    def _scalar(self, raw, actual, src, field, person):
        if person and field in _PROFILE_IDS and raw is not None:
            _require(actual == person["public_id"], "profile identity changed")
            self.summary["youtrack_user_links"] += 1
        elif field in USER_REFS and type(raw) in (str, int) and str(raw) and not TOKEN_RE.fullmatch(str(raw)):
            user = self.engine.state.account(self.namespace + ":" + src, str(raw))
            _require(user and actual == user["public_id"], "user reference changed")
            self.summary["youtrack_user_links"] += 1
        elif person and field in NAME_KEYS:
            _require(actual == (person["token"] if raw else raw), "user name mapping changed")
        elif field in _CONTACT or (person and field in HANDLE_KEYS | {"avatarurl"}):
            _require(isinstance(actual, str) if raw else actual == raw, "invalid masked field")
        elif field in _IDENTIFIERS or field == "type" or not isinstance(raw, str):
            _require(type(raw) is type(actual) and raw == actual, "identifier, link or scalar changed")
            if raw and field in {"idreadable", "issuekey", "taskkey", "shortname", "projectkey"}:
                self.summary["youtrack_keys"] += 1
        else:
            _require(isinstance(actual, str), "text type changed")
            keys = self.engine.project_keys
            if raw != actual:
                self.summary["youtrack_keys"] += _compare_keys(_expected_keys(raw, self.engine), _keys(actual, keys))
                _require(actual == self.engine.clean(raw, count=False), "unexpected text or path change")
            else:
                self.summary["youtrack_keys"] += sum(1 for _ in _keys(raw, keys))
                mapped = self.engine.state.mapped_path(raw)
                _require(mapped is None or mapped == actual, "stale file reference")


class Integrity:
    def __init__(self, work: Path):
        self.work = work
        self.summary = dict(
            input_files=0,
            files_verified=0,
            youtrack_record_files=0,
            youtrack_records=0,
            youtrack_user_links=0,
            youtrack_keys=0,
            attachments_verified=0,
            attachment_bytes=0,
            data_verified=False,
            share_verified=False,
        )
        self._sources = {}
        self._originals = {}
        self._attachments = {}
        self._verified = {}
        self._data = None

    def inventory(self, files, default_source, input_path=None):
        # O(files) memory. Pin the source for lockstep comparison later; no copy of the rows.
        with _checking("input inventory"):
            tar_items = {}
            for item in files:
                _require(item.path not in self._sources, "duplicate input path")
                src = self._sources[item.path] = source_for(item.path, default_source)
                if item.status == "skipped" and item.reason == "attachment_payload":
                    if input_path and input_path.is_file() and not isinstance(item.source_path, ZipMember):
                        tar_items[item.path] = item.size
                    else:
                        fingerprint = _file(item.source_path)
                        _require(fingerprint[0] == item.size, "attachment size changed")
                        self._attachments[item.path] = fingerprint
                elif src == "youtrack" and item.status != "excluded":
                    self._originals[item.path] = _file(item.source_path)
            if tar_items:
                # collect_input intentionally does not extract tar payloads to disk.
                with tarfile.open(input_path, mode="r|*") as tar:
                    for member in tar:
                        name = safe_member(member.name, allow_root=member.isdir())
                        if name in tar_items:
                            _require(
                                member.isfile() and member.size == tar_items.pop(name), "bad tar attachment"
                            )
                            with tar.extractfile(member) as stream:
                                self._attachments[name] = _fingerprint(stream)
                            _require(self._attachments[name][0] == member.size, "truncated tar attachment")
                        tar.members.clear()
                _require(not tar_items, "missing tar attachment")
            self.summary["input_files"] = len(self._sources)

    def verify_file(self, item, target, engine, src, namespace, context):
        with _checking(item.path):
            _require(self._sources.get(item.path) == src, "unknown input or source mismatch")
            if src == "youtrack":
                source = item.source_path
                _require(self._originals.get(item.path) == _file(source), "source changed since inventory")
                suffix = source.suffix.lower()
                if suffix in _RECORDS:
                    records = _Records(engine, namespace, self.summary)
                    dialect = csv_dialect(source) if suffix in {".csv", ".tsv"} else None
                    with closing(_rows(source, dialect)) as before, closing(_rows(target, dialect)) as after:
                        for index, (left, right) in enumerate(zip(before, after, strict=True), 1):
                            with _checking(f"record {index}"):
                                if dialect is not None and index == 1:
                                    _require(
                                        [engine.clean(k, count=False) for k in left] == right,
                                        "CSV header changed",
                                    )
                                    continue
                                records.check(left, right, src, context)
                                self.summary["youtrack_records"] += len(left) if isinstance(left, list) else 1
                    self.summary["youtrack_record_files"] += 1
                elif suffix in TEXT_SUFFIXES:
                    with (
                        closing(_text_keys(source, engine, original=True)) as before,
                        closing(_text_keys(target, engine, original=False)) as after,
                    ):
                        self.summary["youtrack_keys"] += _compare_keys(before, after)
            self._verified[item.path] = (item.output_path, _file(target))
            self.summary["files_verified"] = len(self._verified)

    def verify_data(self, archive_path, files):
        self._data = None
        self.summary.update(
            data_verified=False, share_verified=False, attachments_verified=0, attachment_bytes=0
        )
        with _checking("data ZIP"):
            expected = {}
            seen = set()
            for item in files:
                path, name = item.path, item.output_path
                _require(path in self._sources and path not in seen, "file list changed")
                seen.add(path)
                if path in self._attachments:
                    _require(
                        item.status == "skipped" and item.reason == "attachment_payload", "attachment lost"
                    )
                    fingerprint = self._attachments[path]
                elif item.status == "excluded" and path not in self._verified:
                    continue  # Exclusion policy belongs to runner; generic partial exports are valid.
                else:
                    _require(item.status == "processed" and path in self._verified, "unverified file")
                    checked_name, fingerprint = self._verified[path]
                    _require(checked_name == name, "verified file renamed")
                if self._sources[path] == "youtrack":
                    _require(_OWNER.findall(path) == _OWNER.findall(name), "parent path changed")
                _require(name not in expected, "duplicate output path")
                expected[name] = fingerprint
            _require(seen == self._sources.keys(), "input file missing")
            _verify_zip(archive_path, expected)
            self._data = _file(archive_path)
            self.summary.update(
                attachments_verified=len(self._attachments),
                attachment_bytes=sum(size for size, _ in self._attachments.values()),
                data_verified=True,
            )

    def verify_share(self, share_path, archive_path, public_map_path):
        self.summary["share_verified"] = False
        with _checking("share ZIP"):
            _require(
                self._data is not None and archive_path.name != "entity_map.jsonl", "data ZIP not verified"
            )
            _verify_zip(
                share_path, {archive_path.name: self._data, "entity_map.jsonl": _file(public_map_path)}
            )
            self.summary["share_verified"] = True
