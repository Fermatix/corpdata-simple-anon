import json

import pytest


class FakeProvider:
    identity = "test:model-v1"
    uses_llm = True

    def __init__(self):
        self.calls = 0

    def extract(self, text, *, prompt=""):
        self.calls += 1
        aliases = {
            "Иван Петров": "Иван Петров",
            "Ивану Петрову": "Иван Петров",
            "Петрову": "Иван Петров",
            "Ivan Petrov": "Ivan Petrov",
            "Анна Соколова": "Анна Соколова",
            "John Smith": "John Smith",
        }
        return {
            "entities": [
                {"kind": "PERSON", "text": raw, "canonical": canonical, "confidence": "high"}
                for raw, canonical in aliases.items()
                if raw in text
            ]
        }


@pytest.fixture
def provider():
    return FakeProvider()


@pytest.fixture
def export(tmp_path):
    root = tmp_path / "input"
    (root / "jira").mkdir(parents=True)
    (root / "youtrack").mkdir()
    users = {
        "jira": {
            "source": "jira",
            "id": "account-jira-1",
            "display_name": "Иван Петров",
            "email": "ivan@example.test",
            "username": "ivan.demo",
        },
        "youtrack": {
            "source": "youtrack",
            "id": "1-1",
            "fullName": "Ivan Petrov",
            "email": "ivan@example.test",
            "login": "ipetrov",
        },
    }
    for service, user in users.items():
        (root / service / "users.jsonl").write_text(
            json.dumps(user, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    issue = {
        "id": "account-jira-1",
        "key": "DEV-1",
        "fields": {
            "summary": "Иван Петров исправит импорт",
            "description": "Ответ Ивану Петрову: ivan@example.test; +7 (999) 123-45-67. ИНН 7707083893; ОГРН 1027700132195.",
            "assignee": {
                "accountId": "account-jira-1",
                "displayName": "Иван Петров",
                "emailAddress": "ivan@example.test",
            },
        },
    }
    (root / "jira" / "issues.jsonl").write_text(
        json.dumps(issue, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (root / "youtrack" / "comments.jsonl").write_text(
        json.dumps(
            {
                "id": "1-1",
                "author": {"id": "1-1", "fullName": "Ivan Petrov"},
                "text": "Ivan Petrov проверит тесты",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return root
