from __future__ import annotations

import json
import re
from collections import Counter, OrderedDict

from .entities import (
    PROMPT,
    REVIEW_PROMPT,
    TOKEN_RE,
    AnonError,
    Mention,
    local_mentions,
    normalize,
    validate_entities,
    windows,
)
from .identifiers import VERSION as DETECTOR_VERSION
from .identifiers import technical_number


class Engine:
    def __init__(self, state, provider, chunk_chars=6000):
        self.state, self.provider, self.chunk_chars = state, provider, chunk_chars
        self.pending = []
        self.pending_size = 0
        self.calls = 0
        self.cache_hits = 0
        self.replacements = Counter()
        self.phase = "discovery"
        self.prompt = PROMPT
        self.requests_by_phase = Counter()
        self.cache_hits_by_phase = Counter()
        self.findings_by_phase = Counter()
        self.uncertain_canonicalizations = 0
        self.seen_windows = OrderedDict()
        self.duplicate_windows_skipped = Counter()

    def begin_review(self, number=1):
        self.flush()
        self.phase = f"review_{number}"
        self.prompt = REVIEW_PROMPT
        self.seen_windows.clear()

    def discover(self, text: str) -> str:
        original = text
        for _, _, mention in local_mentions(text):
            self.state.learn(mention)
        if self.phase != "discovery":
            text = self.clean(text, count=False)
        if self.provider.uses_llm and text.strip() and not TOKEN_RE.fullmatch(text.strip()):
            for window in windows(text, self.chunk_chars):
                key = self.state.digest(window)
                if key in self.seen_windows:
                    self.seen_windows.move_to_end(key)
                    self.duplicate_windows_skipped[self.phase] += 1
                    continue
                self.seen_windows[key] = None
                if len(self.seen_windows) > 4096:
                    self.seen_windows.popitem(last=False)
                if self.pending_size + len(window) + 3 > self.chunk_chars:
                    self.flush()
                self.pending.append(window)
                self.pending_size += len(window) + 3
        return original

    def flush(self):
        if not self.pending:
            return
        text = "\n␞\n".join(self.pending)
        key = self.state.digest(
            self.provider.identity + "\x00" + DETECTOR_VERSION + "\x00" + self.prompt + "\x00" + text
        )
        payload = self.state.cached(key)
        if payload is None:
            payload = self.provider.extract(text, prompt=self.prompt)
            mentions = validate_entities(payload, text)
            self.state.cache(key, payload)
            self.calls += 1
            self.requests_by_phase[self.phase] += 1
        else:
            mentions = validate_entities(payload, text)
            self.cache_hits += 1
            self.cache_hits_by_phase[self.phase] += 1
        for mention in mentions:
            replacement = self.state.learn(mention)
            if replacement != mention.text:
                self.findings_by_phase[self.phase] += 1
            self.uncertain_canonicalizations += int(
                mention.uncertainty_reason == "unsupported_canonicalization"
            )
        self.pending.clear()
        self.pending_size = 0

    def spans(self, text: str) -> list[tuple[int, int, str, str]]:
        candidates = []
        certain = set()
        uncertain = set()
        covered = bytearray(len(text))
        for match in TOKEN_RE.finditer(text):
            covered[match.start() : match.end()] = b"\x01" * (match.end() - match.start())
        for start, end, mention in local_mentions(text):
            candidates.append((start, end, self.state.learn(mention), mention.kind))
            certain.add((start, end, mention.kind))
        for kind, norm, token, reason in self.state.matching_aliases(text):
            pattern = r"\s+".join(re.escape(p).replace("е", "[её]") for p in norm.split())
            for match in re.finditer(r"(?<!\w)" + pattern + r"(?!\w)", text, re.I):
                if reason:
                    self.state.record_uncertain(kind, match.group(), reason)

                    uncertain.add(match.span())
                    continue
                if kind not in {"PERSON", "EMAIL", "HANDLE"} and technical_number(text, match.start()):
                    continue
                candidates.append((*match.span(), token, kind))
        normalized_text = normalize(text)
        for (_, norm, _), _row in self.state.skipped_uncertain.items():
            if norm not in normalized_text:
                continue
            pattern = r"\s+".join(re.escape(p).replace("е", "[её]") for p in norm.split())
            for match in re.finditer(r"(?<!\w)" + pattern + r"(?!\w)", text, re.I):
                uncertain.add(match.span())

        selected = []
        for start, end, token, kind in sorted(candidates, key=lambda x: (-(x[1] - x[0]), x[0])):
            if any(covered[start:end]):
                continue
            if (start, end, kind) not in certain and any(
                start < last and end > first
                and not (start <= first and last <= end and (start, end) != (first, last))
                for first, last in uncertain
            ):
                continue
            selected.append((start, end, token, kind))
            covered[start:end] = b"\x01" * (end - start)
        return sorted(selected)

    def clean(self, text: str, *, count=True) -> str:
        mapped = self.state.mapped_path(text)
        if mapped is not None:
            return mapped
        spans = self.spans(text)
        result = []
        previous = 0
        for start, end, token, kind in spans:
            result.extend((text[previous:start], token))
            previous = end
            if count:
                self.replacements[kind] += 1
        result.append(text[previous:])
        return "".join(result)

    def import_aliases(self, path):
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(rows, list):
                raise ValueError
            for row in rows:
                if not isinstance(row, dict) or set(row) - {"kind", "canonical", "values", "seed"}:
                    raise ValueError
                if not isinstance(row.get("values"), list) or not row["values"]:
                    raise ValueError
                if "seed" in row and (not isinstance(row["seed"], str) or not row["seed"].strip()):
                    raise ValueError
                for value in row["values"]:
                    validate_entities(
                        {"entities": [{"kind": row["kind"], "text": value,
                                       "canonical": row["canonical"], "confidence": "high"}]},
                        value,
                    )
                    self.state.learn(Mention(row["kind"], value, row["canonical"]), row.get("seed"))
        except (ValueError, KeyError, TypeError):
            raise AnonError("Invalid --aliases: expected an array of kind/canonical/values[/seed]") from None
