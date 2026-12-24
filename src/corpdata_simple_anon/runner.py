from __future__ import annotations

import hashlib
import html
import json
import os
import re
import tarfile
import tempfile
import zipfile
from contextlib import ExitStack
from pathlib import Path, PurePosixPath

from . import __version__
from .engine import DEFAULT_WORKERS, Engine
from .entities import AnonError, Unsupported
from .formats import FILE_ERRORS, transform_file
from .inputs import DEFAULT_MAX_FILE_MB, FileResult, collect_input, safe_member
from .integrity import Integrity
from .leak_scan import LeakScan
from .packages import add_attachments, build_private, build_share, publish_packages, source_stem
from .redactions import mask_field, sensitive_spans
from .state import State
from .structured import SOURCES, scan_users, secret_field, source_for, transform_record


def check_secrets(value, secrets):
    # Inspect also metadata that is deliberately not rewritten by transform_record.
    if isinstance(value, dict):
        for key, child in value.items():
            if secret_field(key) and child != mask_field(child):
                raise AnonError("residual_secret_field")
            check_secrets(key, secrets)
            check_secrets(child, secrets)
    elif isinstance(value, list):
        for child in value:
            check_secrets(child, secrets)
    elif isinstance(value, str) and sensitive_spans(value, secrets):
        raise AnonError("residual_secret_in_record")


def windows_safe_path(path: str) -> str:
    parts = []
    for part in PurePosixPath(safe_member(path)).parts:
        part = re.sub(r'[<>:"\\|?*\x00-\x1f]', "_", part).rstrip(" .") or "_"
        if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part, re.I):
            part = "_" + part
        parts.append(part)
    return "/".join(parts)


def clean_member_path(path, engine, source):
    if source == "youtrack":
        parts = re.split(r"((?:^|/)(?:issues|articles|projects|links)/[0-9]+-[0-9]+)(?=/)", path)
        path = "".join(part if i % 2 else engine.clean(part) for i, part in enumerate(parts) if part)
    else:
        path = engine.clean(path)
    return windows_safe_path(path)


def _write_reports(directory, files, manifest, error="", identity_issues=(), skipped_uncertain=()):
    with (directory / "report.json").open("w", encoding="utf-8") as report:
        header = json.dumps({"error": error, "identity_issues": list(identity_issues),
                             "skipped_uncertain": list(skipped_uncertain)}, ensure_ascii=False)
        report.write(header[:-1] + ', "files": [\n')
        for index, item in enumerate(files):
            if index:
                report.write(",\n")
            json.dump({"path": item.path, "output_path": item.output_path, "status": item.status,
                       "reason": item.reason, "notes": item.notes}, report, ensure_ascii=False)
        report.write("\n]}\n")
    (directory / "local_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    page = f"""<!doctype html><html lang="en"><meta charset="utf-8"><title>Anonymization report</title>
<style>body{{font:16px system-ui;max-width:1200px;margin:40px auto;padding:0 20px}}
table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #ccc;padding:8px;text-align:left}}</style>
<h1>corpdata-simple-anon</h1><p>Status: {html.escape(manifest["status"])}</p>
<p>Uncertain user links: {len(identity_issues)}. Details are in report.json.</p>
<p>Uncertain candidates skipped: {len(skipped_uncertain)}. Values and reasons are in report.json.</p>
<p>This private report contains source paths and stays with the data owner.</p><p>{html.escape(error)}</p>
<table><tr><th>File</th><th>Status</th><th>Reason</th><th>Review</th></tr>"""
    with (directory / "report.html").open("w", encoding="utf-8") as report:
        report.write(page)
        for item in files:
            row = "".join(f"<td>{html.escape(str(value))}</td>" for value in (
                item.path, item.status, item.reason, ", ".join(item.notes),
            ))
            report.write("<tr>" + row + "</tr>\n")
        report.write("</table></html>")
    for path in directory.iterdir():
        if path.is_file():
            os.chmod(path, 0o600)


def run(
    input_path: Path,
    output: Path,
    state_path: Path,
    provider,
    *,
    tenant=None,
    aliases=None,
    namespace="default",
    source="generic",
    chunk_chars=6000,
    workers=DEFAULT_WORKERS,
    max_file_mb=DEFAULT_MAX_FILE_MB,
    review_passes=1,
    progress=lambda _: None,
) -> dict:
    if review_passes not in {0, 1, 2}:
        raise AnonError("--review-passes must be 0, 1 or 2")
    if max_file_mb < 0:
        raise AnonError("--max-file-mb must be zero or greater")
    if input_path.is_symlink():
        raise AnonError("Input must not be a symbolic link")
    if state_path.is_symlink() or output.is_symlink():
        raise AnonError("--state and --output must not be symbolic links")
    input_path, output, state_path = input_path.resolve(), output.resolve(), state_path.resolve()
    if not input_path.exists():
        raise AnonError("Input file or directory was not found")
    if output.exists() and not output.is_dir():
        raise AnonError("--output must be a directory")
    stem = windows_safe_path(source_stem(input_path))
    full_archive, share_archive = stem + "_full.zip", stem + "_share.zip"
    if any((output / name).exists() or (output / name).is_symlink() for name in (full_archive, share_archive)):
        raise AnonError("Output archive already exists; choose a new --output")
    if input_path.is_dir() and (output.is_relative_to(input_path) or state_path.is_relative_to(input_path)):
        raise AnonError("--output and --state must be outside the input directory")
    if state_path.is_relative_to(output) or output.is_relative_to(state_path):
        raise AnonError("--state and --output must be separate directories")
    output.parent.mkdir(parents=True, exist_ok=True)
    files: list[FileResult] = []
    manifest = {
        "tool": "corpdata-simple-anon",
        "version": __version__,
        "stage": "preclean",
        "replacement_policy": "certain_only",
        "max_file_mb": max_file_mb,
        "attachment_policy": "copy_unchanged",
        "status": "failed",
        "provider": provider.identity.split(":")[0],
        "llm_used": provider.uses_llm,
        "llm_workers": workers,
        "review_passes_requested": review_passes,
        "review_passes_completed": 0,
        "full_archive": full_archive,
        "share_archive": "",
        "data_archive": "",
    }
    with tempfile.TemporaryDirectory(prefix="corpdata-run-", dir=output.parent) as temp:
        work = Path(temp)
        artifacts, cleaned = work / "artifacts", work / "cleaned"
        artifacts.mkdir(mode=0o700)
        cleaned.mkdir(mode=0o700)
        error = ""
        integrity = Integrity(work)
        manifest["integrity"] = integrity.summary
        with ExitStack() as stack, State(state_path, tenant) as state:
            engine = Engine(state, provider, chunk_chars, workers=workers)
            before = state.mapping_summary()
            manifest.update(
                tenant_fingerprint=state.fingerprint, mint_version=state.version,
                mapping_reused=state.reused, mapping_people_before=before["people"],
            )
            action = "reusing" if state.reused else "created"
            progress(f"Company mapping: {action} {state.directory} ({before['people']} people).")
            try:
                state.reset_paths()
                progress("Indexing export; attachments will be copied without anonymization.")
                files = collect_input(input_path, work / "input", stack, max_file_mb, source)
                default_source = source if source != "generic" else source_for(input_path.name, source)
                roster_sources = set()
                skipped = sum(item.status == "skipped" for item in files)
                progress(f"Files: {len(files)}; attachments kept unchanged: {skipped}. Collecting user links.")
                initial = LeakScan(work, state.secrets)
                initial.text(stem)
                for item in files:
                    if item.status == "pending" or item.reason == "attachment_payload":
                        initial.text(item.path)
                    if item.status != "pending":
                        continue
                    src = source_for(item.path, default_source)
                    if src == "generic" and len(roster_sources) == 1:
                        src = next(iter(roster_sources))
                    context = PurePosixPath(item.path).stem.lower()
                    try:

                        def scan(row):
                            for entry in row if isinstance(row, list) else [row]:
                                if (
                                    isinstance(entry, dict)
                                    and isinstance(entry.get("source"), str)
                                    and entry["source"] in SOURCES - {"generic"}
                                ):
                                    roster_sources.add(entry["source"])
                            scan_users(row, state, src, namespace, context)
                            return initial.record(row)

                        transform_file(item.source_path, None, initial.text, scan)
                    except FILE_ERRORS as exc:
                        item.status, item.reason = (
                            "excluded",
                            str(exc) if isinstance(exc, Unsupported) else type(exc).__name__,
                        )
                initial.flush()
                manifest["gitleaks_findings"] = initial.findings
                manifest["gitleaks_input_batches"] = initial.scans
                identity = state.resolve_users()
                manifest["identity_links_by_email"] = identity["linked_by_email"]
                manifest["identity_issues"] = identity["issues"]
                progress(f"Cross-source user links added: {identity['linked_by_email']}.")
                if default_source == "generic" and len(roster_sources) == 1:
                    default_source = next(iter(roster_sources))
                progress("Checking attachment hashes and recording input inventory.")
                integrity.inventory(files, default_source, input_path)
                if aliases:
                    engine.import_aliases(aliases)
                progress("Discovering personal data; LLM responses are cached locally.")
                for index, item in enumerate(files):
                    if item.status != "pending":
                        continue
                    src = source_for(item.path, default_source)
                    context = PurePosixPath(item.path).stem.lower()
                    engine.discover(item.path)
                    try:
                        item.notes = transform_file(
                            item.source_path,
                            None,
                            engine.discover,
                            lambda row, src=src, context=context: transform_record(
                                row, engine, src, namespace, context, True
                            ),
                            engine.spans,
                        )
                        item.status = "discovered"
                    except FILE_ERRORS as exc:
                        item.status, item.reason = (
                            "excluded",
                            str(exc) if isinstance(exc, Unsupported) else type(exc).__name__,
                        )
                    if (index + 1) % 25 == 0:
                        progress(f"Scanned {index + 1}/{len(files)}, LLM requests: {engine.calls}.")
                engine.flush()
                if provider.uses_llm:
                    for number in range(1, review_passes + 1):
                        progress(f"Reviewing missed personal data: pass {number}/{review_passes}.")
                        engine.begin_review(number)
                        for item in files:
                            if item.status != "discovered":
                                continue
                            src = source_for(item.path, default_source)
                            context = PurePosixPath(item.path).stem.lower()
                            engine.discover(item.path)
                            try:
                                transform_file(
                                    item.source_path,
                                    None,
                                    engine.discover,
                                    lambda row, src=src, context=context: transform_record(
                                        row, engine, src, namespace, context, True
                                    ),
                                    engine.spans,
                                )
                            except FILE_ERRORS as exc:
                                item.status, item.reason = (
                                    "excluded",
                                    str(exc) if isinstance(exc, Unsupported) else type(exc).__name__,
                                )
                        engine.flush()
                        manifest["review_passes_completed"] += 1
                final = LeakScan(work)
                occupied = {}
                for item in files:
                    if item.status != "discovered" and item.reason != "attachment_payload":
                        continue
                    item.output_path = clean_member_path(item.path, engine, source_for(item.path, default_source))
                    if sensitive_spans(item.output_path, state.secrets):
                        raise AnonError("residual_secret_in_path")
                    collision_key = item.output_path.casefold()
                    if collision_key in occupied:
                        raise AnonError("Anonymization caused a filename collision; refine --aliases")
                    occupied[collision_key] = item.path
                    final.text(item.output_path)
                    state.add_path(item.path, item.output_path)
                progress("Applying replacements and verifying files.")
                for item in files:
                    if item.status != "discovered":
                        continue
                    src = source_for(item.path, default_source)
                    context = PurePosixPath(item.path).stem.lower()
                    target = cleaned.joinpath(*PurePosixPath(item.output_path).parts)
                    try:
                        item.notes = transform_file(
                            item.source_path,
                            target,
                            engine.clean,
                            lambda row, src=src, context=context: transform_record(
                                row, engine, src, namespace, context
                            ),
                            engine.spans,
                        )

                        def verify_text(value):
                            if sensitive_spans(value, state.secrets):
                                raise AnonError("residual_secret_in_text")
                            if engine.spans(value):
                                raise Unsupported("residual_known_identifier")
                            return final.text(value)

                        def verify_record(value):
                            check_secrets(value, state.secrets)
                            result = transform_record(value, engine, src, namespace, context)
                            if result != value:
                                raise Unsupported("residual_structured_identifier")
                            return final.record(value)

                        transform_file(target, None, verify_text, verify_record, engine.spans)
                        integrity.verify_file(item, target, engine, src, namespace, context)
                        item.status = "processed"
                    except FILE_ERRORS as exc:
                        target.unlink(missing_ok=True)
                        item.status, item.reason = (
                            "excluded",
                            str(exc) if isinstance(exc, Unsupported) else type(exc).__name__,
                        )
                if any(item.status == "excluded" and (
                    source_for(item.path, default_source) == "youtrack" or item.reason.startswith("residual_")
                ) for item in files):
                    raise AnonError("Input file failed verification or cannot be processed")
                ambiguous = state.ambiguous_count()
                manifest["ambiguous_person_aliases"] = ambiguous
                partial = (
                    not provider.uses_llm
                    or not review_passes
                    or any(item.status not in {"processed", "skipped"} or item.notes for item in files)
                )
                manifest["status"] = "partial" if partial else "complete"
                public_stem = windows_safe_path(engine.clean(stem, count=False))
                archive_path = artifacts / (public_stem + "_anonymized.zip")
                with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    for item in files:
                        if item.status == "processed":
                            archive.write(cleaned / item.output_path, arcname=item.output_path)
                    if skipped:
                        progress("Copying attachment payloads unchanged.")
                        add_attachments(archive, input_path, files)
                integrity.verify_data(archive_path, files)
                public_map = artifacts / "entity_map.jsonl"
                state.export_public(public_map)
                final.text(archive_path.name)
                with public_map.open(encoding="utf-8") as mapping:
                    for line in mapping:
                        final.text(line)
                final.flush()
                manifest["gitleaks_output_batches"] = final.scans
                staged_share = work / share_archive
                build_share(staged_share, archive_path, public_map)
                integrity.verify_share(staged_share, archive_path, public_map)
                manifest["archive_sha256"] = _file_hash(archive_path)
                manifest["data_archive"] = archive_path.name
                manifest["share_archive"] = public_stem + "_share.zip"
                state.mark_published()
            except (AnonError, OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
                error = str(exc) if isinstance(exc, AnonError) else type(exc).__name__
                manifest["status"] = "failed"
                manifest["share_archive"] = manifest["data_archive"] = ""
                for path in artifacts.glob("*.zip"):
                    path.unlink()
            after = state.mapping_summary()
            manifest.update(
                mapping_people_after=after["people"],
                mapping_sources=after["sources"],
                files_total=len(files),
                files_processed=sum(f.status == "processed" for f in files),
                files_excluded=sum(f.status == "excluded" for f in files),
                files_skipped=sum(f.status == "skipped" for f in files),
                attachment_bytes_skipped=sum(f.size for f in files if f.reason == "attachment_payload"),
                files_need_review=sum(bool(f.notes) for f in files),
                llm_requests=engine.calls,
                llm_cache_hits=engine.cache_hits,
                replacements=dict(engine.replacements),
                llm_requests_by_phase=dict(engine.requests_by_phase),
                llm_cache_hits_by_phase=dict(engine.cache_hits_by_phase),
                llm_findings_by_phase=dict(engine.findings_by_phase),
                llm_duplicate_windows_skipped_by_phase=dict(engine.duplicate_windows_skipped),
                ignored_model_suggestions=engine.ignored_model_suggestions,
                uncertain_canonicalizations=engine.uncertain_canonicalizations,
                uncertain_candidates_skipped=len(state.skipped_uncertain),
                uncertain_candidates_by_reason=state.uncertainty_counts(),
            )
            _write_reports(
                artifacts, files, manifest, error, state.identity_issues,
                list(state.skipped_uncertain.values()),
            )
            snapshot = work / "mapping.sqlite3"
            state.snapshot(snapshot)
            progress("Packaging full and share archives.")
            packages = work / "packages"
            build_private(artifacts, snapshot, packages, manifest)
            if manifest["share_archive"]:
                os.chmod(staged_share, 0o600)
                os.link(staged_share, packages / manifest["share_archive"])
            publish_packages(packages, output)
            progress(f"Company mapping saved: {after['people']} people; sources: {', '.join(after['sources']) or 'none'}.")
    if error:
        progress("Error: " + error)
    return manifest


def _file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()
