from __future__ import annotations

import json
import os
import re
import tempfile
from collections import Counter
from pathlib import Path

from .engine import Engine
from .entities import KINDS, AnonError
from .formats import jsonl_rows
from .identifiers import VERSION
from .state import State


def _cases(path):
    for row in jsonl_rows(path):
        if not isinstance(row, dict) or not isinstance(row.get("text"), str):
            raise AnonError("Evaluation: each record must contain text and expected")
        annotations = row.get("expected")
        if not isinstance(annotations, list) or len(annotations) > 4096:
            raise AnonError("Evaluation: expected must be an array of entities")
        expected = set()
        for item in annotations:
            if not isinstance(item, dict) or item.get("kind") not in KINDS:
                raise AnonError("Evaluation: unknown entity kind")
            raw = item.get("text")
            if not isinstance(raw, str) or not raw or raw not in row["text"]:
                raise AnonError("Evaluation: annotated substring is absent from text")
            if "start" in item:
                start = item["start"]
                if type(start) is not int or start < 0 or row["text"][start:start + len(raw)] != raw:
                    raise AnonError("Evaluation: invalid start offset")
                expected.add((start, start + len(raw), item["kind"]))
            else:
                expected.update((*m.span(), item["kind"]) for m in re.finditer(re.escape(raw), row["text"]))
        yield row["text"], expected


def _metrics(tp, fp, fn):
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    f1 = 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else None
    return {"tp": tp, "fp": fp, "fn": fn, "precision": precision, "recall": recall, "f1": f1}


def evaluate(dataset: Path, output: Path, provider, *, review_passes=1, chunk_chars=6000):
    if review_passes not in {0, 1, 2} or not 1000 <= chunk_chars <= 24000:
        raise AnonError("Evaluation: check review-passes and chunk-chars")
    if output.exists() or output.is_symlink():
        raise AnonError("Report file already exists; choose a new --output")
    counts = {kind: Counter() for kind in KINDS}
    cases = 0
    failing = []
    with tempfile.TemporaryDirectory(prefix="corpdata-evaluation-") as temporary:
        with State(Path(temporary) / "state") as state:
            engine = Engine(state, provider, chunk_chars)
            for text, _ in _cases(dataset):
                engine.discover(text)
                cases += 1
            if not cases:
                raise AnonError("Evaluation: empty dataset")
            engine.flush()
            if provider.uses_llm:
                for number in range(1, review_passes + 1):
                    engine.begin_review(number)
                    for text, _ in _cases(dataset):
                        engine.discover(text)
                    engine.flush()
            for index, (text, expected) in enumerate(_cases(dataset), 1):
                predicted = {(start, end, kind) for start, end, _, kind in engine.spans(text)}
                for metric, spans in (("tp", predicted & expected), ("fp", predicted - expected),
                                      ("fn", expected - predicted)):
                    for _, _, kind in spans:
                        counts[kind][metric] += 1
                if predicted != expected and len(failing) < 100:
                    failing.append(index)
            by_kind = {kind: _metrics(c["tp"], c["fp"], c["fn"]) for kind, c in counts.items()}
            totals = sum(counts.values(), Counter())
            report = {
                "schema": "corpdata-simple-anon.evaluation.v1",
                "matching": "exact_span_and_kind", "detector_version": VERSION,
                "provider": provider.identity.split(":")[0],
                "model": getattr(provider, "model", "") or ("provider-default" if provider.uses_llm else "rules"),
                "cases": cases, "failing_case_numbers_first_100": failing,
                "review_passes": review_passes if provider.uses_llm else 0,
                "total": _metrics(totals["tp"], totals["fp"], totals["fn"]), "by_kind": by_kind,
                "llm_requests_by_phase": dict(engine.requests_by_phase),
            }
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=output.parent,
                                         prefix="anon-evaluation-", delete=False) as stream:
            temporary_path = Path(stream.name)
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.link(temporary_path, output)
    finally:
        if temporary_path:
            temporary_path.unlink(missing_ok=True)
    return report
