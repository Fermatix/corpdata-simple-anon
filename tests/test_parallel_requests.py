import threading

import pytest
from tools.bundles import read_artifact

from corpdata_simple_anon.cli import parser
from corpdata_simple_anon.engine import Engine
from corpdata_simple_anon.entities import AnonError
from corpdata_simple_anon.runner import run
from corpdata_simple_anon.state import State


@pytest.mark.parametrize(("args", "workers"), [
    (["--workers", "1"], 1), (["--workers", "2"], 2), (["--workers", "4"], 4),
    ([], 8), (["--workers", "16"], 16),
])
def test_concurrent_responses_are_applied_in_input_order(tmp_path, args, workers):
    names = ["amber", "birch", "cedar", "dune", "elm", "fir", "glen", "heath",
             "iris", "juniper", "kelp", "larch", "moss", "nettle", "oak", "pine"]
    barrier = threading.Barrier(workers, timeout=5)
    returned = [threading.Event() for _ in names]
    completion = []

    class Provider:
        identity = "test:ordered"
        uses_llm = True

        def extract(self, text, *, prompt):
            name = text.split()[0]
            index = names.index(name)
            barrier.wait()
            if (index + 1) % workers:
                assert returned[index + 1].wait(5)
            completion.append(name)
            returned[index].set()
            return {"entities": [{"kind": "PROJECT", "text": name, "canonical": name, "confidence": "high"}]}

    with State(tmp_path / "state") as state:
        limit = parser().parse_args(["run", *args]).workers
        assert limit == workers
        engine = Engine(state, Provider(), chunk_chars=40, workers=limit)
        for name in names:
            engine.discover(f"{name} release notes for this week")
        engine.flush()
        assert engine.calls == len(names)
        rows = state.db.execute("SELECT canonical FROM entities WHERE kind='PROJECT' ORDER BY id")
        assert [row[0] for row in rows] == names
        assert completion == [n for i in range(0, len(names), workers) for n in reversed(names[i:i + workers])]


def test_parallel_review_and_warm_cache(tmp_path):
    class Provider:
        identity = "test:empty"
        uses_llm = True

        def extract(self, text, *, prompt):
            return {"entities": []}

    with State(tmp_path / "state") as state:
        for warm in (False, True):
            engine = Engine(state, Provider(), chunk_chars=32, workers=3)
            for review in (False, True):
                if review:
                    engine.begin_review()
                for name in ("sun", "moon", "river", "tree", "hill"):
                    engine.discover(f"The sample name is {name} today")
                engine.flush()
            counts = {"discovery": 5, "review_1": 5}
            assert dict(engine.requests_by_phase) == ({} if warm else counts)
            assert dict(engine.cache_hits_by_phase) == (counts if warm else {})


def test_failed_parallel_batch_does_not_publish_share(tmp_path):
    barrier = threading.Barrier(2, timeout=5)

    class Provider:
        identity = "test:error"
        uses_llm = True

        def extract(self, text, *, prompt):
            barrier.wait()
            if "entry" in text:
                raise ValueError("private error details")
            return {"entities": []}

    path = tmp_path / "sample.jsonl"
    path.write_text("".join(f'{{"text":"entry {i} for parallel verification"}}\n' for i in range(10)))
    output = tmp_path / "output"
    result = run(path, output, tmp_path / "state", Provider(), workers=2, chunk_chars=52)
    assert result["status"] == "failed" and not list(output.glob("*_share.zip"))
    report = read_artifact(output, "report.json")
    assert b"LLM request failed: ValueError" in report and b"private error details" not in report


@pytest.mark.parametrize("workers", [0, -1])
def test_invalid_worker_limit(tmp_path, provider, workers):
    with State(tmp_path / "state") as state, pytest.raises(AnonError, match="workers"):
        Engine(state, provider, workers=workers)
