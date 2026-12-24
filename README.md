# corpdata-simple-anon

Lightweight PII anonymization with stable user mappings.

```sh
make setup
make run
```
`make run` asks for the export path and connection: ChatGPT/Claude subscription or OpenAI/Anthropic API.
Existing CLI authorization is reused; otherwise sign-in opens.

**Agent prompt**

```text
Set up and run corpdata-simple-anon.
Ensure Git, Python 3.10+ with pip/venv, and Make are installed.

git clone https://github.com/Fermatix/corpdata-simple-anon.git
cd corpdata-simple-anon
make setup
make run

Use an interactive terminal (TTY). Ask me for the export path and connection.
Supported connections: Codex/Claude subscription or OpenAI/Anthropic API.
For subscriptions, install the selected CLI if missing; reuse authorization or let me sign in.
For API connections, let me enter the key in the terminal.
Keep state/company between exports from the same company.
After completion, report the status and paths to both output ZIPs.
```
