# corpdata-simple-anon

Lightweight PII anonymization with stable user mappings. Python 3.10+; uncertain matches stay unchanged. Streams ZIP data; copies attachments without anonymizing their contents.

```sh
make setup
make run
```
`make run` asks for the export path and connection: ChatGPT/Claude subscription or OpenAI/Anthropic API.
Existing CLI authorization is reused; otherwise sign-in opens. API keys are entered visibly and kept for this run.
Optional: copy `.env.example` to `.env` and fill in keys; `.env` loads automatically, without overriding environment variables.
API defaults: `gpt-6.1-sol` / `claude-opus-5-5`; override with `MODEL=...` or `OPENAI_MODEL` / `ANTHROPIC_MODEL`.
Output: `output/<name>_share.zip` (anonymized ZIP with original attachment bodies + public map) and `<name>_full.zip` (private inputs, state, reports).
Overrides: `IN`, `PROVIDER`, `SOURCE`, `MODEL`, `OUT`, `STATE` (default `state/company`). Tests: `make test`.
