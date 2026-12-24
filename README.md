# corpdata-simple-anon

Lightweight PII anonymization with stable user mappings.

Install [Gitleaks](https://github.com/gitleaks/gitleaks/releases/tag/v8.30.1)
(tested with 8.30.1) on `PATH` first. On macOS, use `brew install gitleaks`.
`make setup` installs the Python dependencies; rerun it when upgrading.

```sh
make setup
make run
```
`make run` asks for the export path and connection: ChatGPT/Claude subscription or OpenAI/Anthropic API.
Existing CLI authorization is reused; otherwise sign-in opens.

After setup, a successful run prints only `Архив подготовлен.`. Look in `output/`
(or `OUT` / `--output`) for the archives. The `*_full.zip` archive is private and
contains `result/report.json` and `result/local_manifest.json` for diagnostics.
The Python CLI returns 0 for `complete`, 3 for `partial`, and 1 for `failed`.
Partial and failed runs never print the success message. Make reports nonzero
CLI exits as a failed target; use the Python CLI if you need the exact exit code.

### Local checks

Gitleaks scans batches of decoded fields, document text and paths before the
first model request. The scanner runs in a private temporary directory, with
no configuration from the export. Specific findings are indexed in memory
with `ahocorasick-rs`. The generic API key heuristic alone does not trigger a
replacement: it also matches benign cache keys. Existing credential rules
still apply. Petrovich expands known Russian names where the order and gender
can be resolved. `phonenumberslite` checks additional context-labeled numbers.

An independent Gitleaks pass checks the transformed text, paths and public map.
Scanner failures and residual specific findings prevent publication. Recognized
attachment payloads bypass both scans and are verified by size and SHA-256.

To compare revisions offline, run `PYTHONPATH=src:tests .venv/bin/python tests/tools/benchmark_hybrid.py`.
Change `src` to the other revision's source directory and keep the same test
script. Each run reports the input digest, cold and warm timings, requests,
leak counts, neutral text controls, key preservation and attachment checks.
The provider is simulated; these timings exclude live model latency.

**Agent prompt**

```text
Set up and run corpdata-simple-anon.
Ensure Git, Python 3.10+ with pip/venv, Make and Gitleaks 8.30.1 are installed.

git clone https://github.com/Fermatix/corpdata-simple-anon.git
cd corpdata-simple-anon
make setup
make run

Use an interactive terminal (TTY). Ask me for the export path and connection.
Supported connections: Codex/Claude subscription or OpenAI/Anthropic API.
For subscriptions, install the selected CLI if missing; reuse authorization or let me sign in.
For API connections, let me enter the key in the terminal.
Keep state/company between exports from the same company.
On success, reply only with «Архив подготовлен.». Never report success for a partial or failed run.
```
