import json
import random
import string
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest
from tools.bundles import open_data, read_artifact
from tools.hybrid_sample import ATTACHMENT, RecordingProvider

from corpdata_simple_anon import leak_scan, runner
from corpdata_simple_anon.entities import AnonError
from corpdata_simple_anon.redactions import SecretIndex, sensitive_spans
from corpdata_simple_anon.state import State


def token(seed):
    return "glpat-" + "".join(random.Random(seed).choices(string.ascii_letters + string.digits, k=20))


def test_index_overlapping_unicode_and_incremental_updates():
    index = SecretIndex()
    index.remember(["абвгде", {"nested": "гдежзи"}])
    assert sensitive_spans("🙂абвгдежзи!", index) == [(1, 10, "SECRET_REDACTED", "SECRET")]
    index.remember("new-credential")
    assert sensitive_spans("prefixnew-credentialsuffix", index) == [(6, 20, "SECRET_REDACTED", "SECRET")]


def test_real_scanner_before_first_request_and_during_verification(tmp_path, monkeypatch):
    # Neither a local config nor an inline allow comment should suppress a finding.
    monkeypatch.setenv("GITLEAKS_CONFIG", "bad-config.toml")
    monkeypatch.setenv("GITLEAKS_CONFIG_TOML", "bad config")
    monkeypatch.setattr(leak_scan, "_BATCH", 20000)
    source = tmp_path / "youtrack.zip"
    out = tmp_path / "out"
    secrets = [token(i) for i in range(5)]
    payload = token(55).encode()
    cache = "cache_key=JjVBw7QnP6z5gMWeKtUQ"
    with ZipFile(source, "w") as archive:
        archive.writestr("issues.jsonl", json.dumps({
            "idReadable": "BANK-123", "summary": "См. " + secrets[0] + " # gitleaks:allow",
            "description": "x " * (leak_scan._BLOCK // 2 - 4) + secrets[1] + " end",
        }))
        archive.writestr(secrets[2] + ".txt", f"{cache}\n{secrets[3]}\nBANK-123")
        archive.writestr("table.csv", f"field,other\n{secrets[4]},test\n")
        archive.writestr(ATTACHMENT, payload)
    provider = RecordingProvider()
    manifest = runner.run(source, out, tmp_path / "state", provider, source="youtrack")
    assert manifest["status"] == "complete"
    assert manifest["gitleaks_findings"] == 5
    assert manifest["gitleaks_input_batches"] >= 2
    assert manifest["gitleaks_output_batches"] >= 1
    assert provider.requests
    wire = "\n".join(provider.requests)
    with open_data(out) as archive:
        assert archive.read(ATTACHMENT) == payload and payload.decode() not in wire
        assert archive.read("SECRET_REDACTED.txt").decode() == f"{cache}\nSECRET_REDACTED\nBANK-123"
        assert json.loads(archive.read("issues.jsonl"))["idReadable"] == "BANK-123"
        data = "\n".join(archive.read(k).decode() for k in archive.namelist() if k != ATTACHMENT)
    assert all(value not in wire + data for value in secrets)


def test_independent_scan_blocks_new_leak_in_public_map(tmp_path, monkeypatch):
    source = tmp_path / "note.txt"
    source.write_text("Nothing sensitive.")
    out = tmp_path / "result"
    monkeypatch.setattr(State, "export_public", lambda self, path: path.write_text(json.dumps({"name": token(1)})))
    result = runner.run(source, out, tmp_path / "state", RecordingProvider())
    assert result["status"] == "failed" and not list(out.glob("*_share.zip"))
    assert json.loads(read_artifact(out, "report.json"))["error"] == "residual_gitleaks_secret"


@pytest.mark.parametrize("failure", ["missing", "timeout", "malformed", "decoded", "error"])
def test_scanner_errors_never_publish_or_echo_findings(tmp_path, monkeypatch, capsys, failure):
    source = tmp_path / "note.txt"
    source.write_text("Nothing sensitive.")
    out = tmp_path / "output"
    provider = RecordingProvider()
    raw = token(99)

    def fail(cmd, **kwargs):
        assert Path(kwargs["cwd"]).parent.parent == tmp_path
        if failure == "missing":
            raise FileNotFoundError(raw)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 120, output=raw)
        if failure == "error":
            raise subprocess.CalledProcessError(1, cmd, stderr=raw)
        report = [{"RuleID": "gitlab-pat", "File": "part-0.txt", "Secret": raw}]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report) if failure == "decoded" else raw, stderr=b"")

    monkeypatch.setattr(subprocess, "run", fail)
    result = runner.run(source, out, tmp_path / "state", provider)
    assert not provider.requests and result["status"] == "failed" and not list(out.glob("*_share.zip"))
    report = read_artifact(out, "report.json").decode()
    assert json.loads(report)["error"].startswith("gitleaks_")
    console = capsys.readouterr()
    assert raw not in console.out + console.err + report


@pytest.mark.parametrize("value", ["SECRET_REDACTED", "SECRET_REDACTEDextra12345"])
def test_scanner_checks_the_entire_header_value(tmp_path, value):
    header = f"curl -H 'Authorization: Bearer {value}' example.test"
    index = SecretIndex()
    initial = leak_scan.LeakScan(tmp_path, index)
    initial.text(header)
    initial.flush()
    final = leak_scan.LeakScan(tmp_path)
    final.text(header)
    if value == "SECRET_REDACTED":
        assert not index.values
        final.flush()
    else:
        assert value in index.values
        with pytest.raises(AnonError, match="residual_gitleaks_secret"):
            final.flush()
