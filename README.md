# corpdata-simple-anon

Lightweight PII anonymization with stable user mappings.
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

**Agent prompt**

```text
Set up and run corpdata-simple-anon.
Ensure Git, Python 3.10+ with pip/venv, Make and Gitleaks 8.30.1 are installed.

git clone https://github.com/Fermatix/corpdata-simple-anon.git
cd corpdata-simple-anon
make setup
make run

Use an interactive terminal (TTY). Ask me for the export path and connection.
By default, the tool sends up to 8 model requests at once; if you need more and your provider allows it, use a higher limit such as `make run WORKERS=16`.
Supported connections: Codex/Claude subscription or OpenAI/Anthropic API.
For subscriptions, install the selected CLI if missing; reuse authorization or let me sign in.
For API connections, let me enter the key in the terminal.
Keep state/company between exports from the same company.
On success, reply only with «Архив подготовлен.». Never report success for a partial or failed run.
```
