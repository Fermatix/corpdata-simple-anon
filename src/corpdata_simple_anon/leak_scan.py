"""Bounded Gitleaks scans of decoded text, never raw archives or attachment payloads."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from .entities import AnonError

# Leave room for four-byte UTF-8 characters below Gitleaks' 100 kB fragment boundary.
_BLOCK = 24000
_OVERLAP = 4096
_BATCH = 2_000_000


class LeakScan:
    """Collect unique fields per batch. With no index, reject any specific finding."""

    def __init__(self, work, index=None):
        self.work = work
        self.index = index
        self.fields = {}
        self.size = 0
        self.scans = 0
        self.findings = 0

    def record(self, value):
        if isinstance(value, dict):
            for key, child in value.items():
                self.text(key)
                self.record(child)
        elif isinstance(value, list):
            for child in value:
                self.record(child)
        elif isinstance(value, str):
            self.text(value)
        return value

    def text(self, value):
        if value and value not in self.fields:
            self.fields[value] = None
            self.size += len(value) + 2
            if self.size >= _BATCH or len(self.fields) >= 50000:
                self.flush()
        return value

    def _blocks(self):
        parts = []
        size = 0
        for field in self.fields:
            # Keep normal fields intact. Overlap long fields rather than letting
            # an arbitrary scanner read boundary bisect a credential.
            start = 0
            while len(field) - start > _BLOCK:
                yield field[start : start + _BLOCK]
                start += _BLOCK - _OVERLAP
            piece = field[start:]
            if parts and size + len(piece) + 2 > _BLOCK:
                yield "\n\n".join(parts)
                parts, size = [], 0
            parts.append(piece)
            size += len(piece) + 2
        if parts:
            yield "\n\n".join(parts)

    def flush(self):
        if not self.fields:
            return
        # Never accept config/ignore files from the export or put findings in logs.
        with tempfile.TemporaryDirectory(dir=self.work) as tmp:
            blocks = {}
            for i, block in enumerate(self._blocks()):
                name = f"part-{i}.txt"
                blocks[name] = block
                (Path(tmp) / name).write_bytes(b"\n" + block.encode("utf-8") + b"\n")
            self.fields.clear()
            self.size = 0
            self.scans += 1
            try:
                result = subprocess.run(
                    ["gitleaks", "dir", "--no-banner", "--no-color", "--log-level", "error",
                     "--ignore-gitleaks-allow", "--exit-code", "0", "--report-format", "json",
                     "--report-path", "-", "."],
                    cwd=tmp, capture_output=True, check=True, timeout=120,
                    env={k: os.environ[k] for k in ("PATH", "SystemRoot") if k in os.environ},
                )
                rows = json.loads(result.stdout)
                if not isinstance(rows, list) or result.stderr:
                    raise ValueError
                for row in rows:
                    rule = row["RuleID"]
                    if rule == "generic-api-key":
                        continue  # Bare cache keys and other high-entropy IDs are not credentials.
                    secret = row["Secret"]
                    if not rule or not isinstance(secret, str) or not secret:
                        raise ValueError
                    if rule == "curl-auth-header" and secret == "SECRET_REDACTED":
                        continue
                    if self.index is None:
                        raise AnonError("residual_gitleaks_secret")
                    # Never forward a decoded-only match we cannot mask in the original text.
                    if len(secret.strip()) < 6 or secret not in blocks[Path(row["File"]).name]:
                        raise AnonError("gitleaks_unmappable_finding")
                    self.index.remember(secret)
                    self.findings += 1
            except FileNotFoundError:
                raise AnonError("gitleaks_not_installed") from None
            except (subprocess.SubprocessError, KeyError, TypeError, ValueError):
                raise AnonError("gitleaks_scan_failed") from None
