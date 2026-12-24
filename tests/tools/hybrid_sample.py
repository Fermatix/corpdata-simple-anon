"""Synthetic two-project export and a recording provider. No network or credentials."""

import json
from zipfile import ZipFile

ATTACHMENT = "issues/BANK-123/files/demo.bin"
PAYLOAD = b"\x00raw attachment only\xff"
MARKERS = ("Иван Тестов", "ivan@example.org", "10.1.2.3", "demo-secret", "tracker.internal")


def sample(path, count=2):
    with ZipFile(path, "w") as archive:

        def rows(name, records):
            with archive.open(name + ".jsonl", "w") as target:
                for record in records:
                    target.write((json.dumps(record, ensure_ascii=False) + "\n").encode())

        rows("users", [{"id": "u1", "fullName": MARKERS[0], "email": MARKERS[1]}])
        rows(
            "projects",
            [
                {"id": "p1", "shortName": "BANK", "name": "Северный банк"},
                {"id": "p2", "shortName": "OPS", "name": "Маяк Сервис"},
            ],
        )
        rows(
            "issues",
            (
                {
                    "id": f"2-{i}",
                    "idReadable": ("OPS" if i % 2 else "BANK") + f"-{123 + i}",
                    "projectId": "p2" if i % 2 else "p1",
                    "reporterId": "u1",
                    "summary": f"Задача {i}: Иван Тестов, ivan@example.org, сервер 10.1.2.3, token=demo-secret",
                    "description": "https://tracker.internal/issue/BANK-123 Уточнить у Анны Орловой.",
                }
                for i in range(count)
            ),
        )
        rows(
            "comments",
            [
                {
                    "id": "c1",
                    "issueId": "2-0",
                    "authorId": "u1",
                    "text": "Северный банк: см. OPS-124 и BANK. Linux, Москва.",
                }
            ],
        )
        rows(
            "articles",
            [{"id": "a1", "projectId": "p2", "text": "Продукт КедрПлюс для ООО ВекторТест, филиал Сосновка"}],
        )
        archive.writestr(ATTACHMENT, PAYLOAD)
    return path


class RecordingProvider:
    identity = "recording:synthetic"
    uses_llm = True

    def __init__(self):
        self.requests = []

    def extract(self, text, *, prompt):
        self.requests.append(text)
        candidates = [("PERSON", "Анны Орловой", "Анна Орлова")]
        if "PRODUCT" in prompt:
            candidates += [
                ("PRODUCT", "КедрПлюс", "КедрПлюс"),
                ("COMPANY", "ВекторТест", "ВекторТест"),
                ("GEO", "Сосновка", "Сосновка"),
                ("PROJECT", "BANK-123", "BANK-123"),
            ]
        return {
            "entities": [
                dict(kind=k, text=t, canonical=c, confidence="high") for k, t, c in candidates if t in text
            ]
        }
