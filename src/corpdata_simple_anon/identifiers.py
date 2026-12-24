from __future__ import annotations

import re
from datetime import date

VERSION = "identifiers-v3-hybrid"
_INN_REGIONS = frozenset((*range(1, 96), 99))
_SEPARATOR = r"[ \u00a0\u202f-]?"
_TECHNICAL = re.compile(
    r"(?:\b(?:task|issue|project|record|timestamp|unix|epoch|id|тикет|задач[аиу]?|проект))"
    r"\s*[:#№=/-]?\s*$", re.I
)
_BARE = re.compile(r"(?<![\w.+-])(?:[0-9]{15}|[0-9]{13}|[0-9]{12}|[0-9]{10})(?![\w.-])")
_SNILS = re.compile(r"(?<!\w)[0-9]{3}-[0-9]{3}-[0-9]{3}[ \u00a0\u202f-]?[0-9]{2}(?!\w)")


def digits(value: str) -> str:
    return re.sub(r"[^0-9]", "", value)


def inn_ok(value: str) -> bool:
    if not value.isascii() or not value.isdigit() or len(value) not in {10, 12}:
        return False
    if len(set(value)) == 1 or int(value[:2]) not in _INN_REGIONS:
        return False
    numbers = [int(c) for c in value]

    def check(weights):
        return sum(a * b for a, b in zip(weights, numbers)) % 11 % 10

    if len(value) == 10:
        return check((2, 4, 10, 3, 5, 9, 4, 6, 8)) == numbers[9]
    return (
        check((7, 2, 4, 10, 3, 5, 9, 4, 6, 8)) == numbers[10]
        and check((3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)) == numbers[11]
    )


def ogrn_ok(value: str) -> bool:
    if not value.isascii() or not value.isdigit() or len(value) not in {13, 15}:
        return False
    if len(set(value)) == 1 or not 1 <= int(value[3:5]) <= 99:
        return False
    if not 2 <= int(value[1:3]) <= min(99, date.today().year - 2000 + 1):
        return False
    if len(value) == 13:
        return value[0] in "125" and int(value[:-1]) % 11 % 10 == int(value[-1])
    return value[0] in "34" and int(value[:-1]) % 13 % 10 == int(value[-1])


def snils_ok(value: str) -> bool:
    value = digits(value)
    if len(value) != 11 or len(set(value[:9])) == 1:
        return False
    check = sum(int(c) * weight for c, weight in zip(value[:9], range(9, 0, -1))) % 101
    return (0 if check == 100 else check) == int(value[9:])


def technical_number(text: str, start: int) -> bool:
    return bool(_TECHNICAL.search(text[max(0, start - 64):start]))


def _number(lengths):
    return "(?:" + "|".join(r"[0-9](?:" + _SEPARATOR + r"[0-9]){" + str(n - 1) + "}"
                              for n in sorted(lengths, reverse=True)) + ")"


_LABELS = (
    ("INN", r"\b(?:ИНН|INN|tax\s*id)", _number((10, 12))),
    ("OGRN", r"\b(?:ОГРН(?:ИП)?|OGRN(?:IP)?)", _number((13, 15))),
    ("SNILS", r"\b(?:СНИЛС|SNILS)", _number((11,))),
    ("ACCOUNT", r"\b(?:р/?с|расч[её]тный\s+сч[её]т|bank\s+account)", _number((20,))),
    ("PASSPORT", r"\b(?:паспорт|passport)", _number((10,))),
    ("NUMBER", r"\b(?:договор(?:а|у|ом)?|contract|document|документ(?:а)?)",
     r"[A-Za-zА-Яа-яЁё0-9][\w/-]*"),
)
LABELED = [
    (kind, re.compile(label + (r"\s*(?:№|#|номер|number|no\.?)\s*" if kind == "NUMBER"
                              else r"\s*[:№#=-]?\s*") + "(" + number + r")(?!\w)", re.I))
    for kind, label, number in _LABELS
]


def validated_numbers(text: str):
    for match in _BARE.finditer(text):
        value = match.group()
        if technical_number(text, match.start()):
            continue

        if len(value) == 10 and 946684800 <= int(value) <= 4102444800:
            continue
        kind = "INN" if inn_ok(value) else "OGRN" if ogrn_ok(value) else ""
        if kind:
            yield kind, match
    for match in _SNILS.finditer(text):
        if snils_ok(match.group()) and not technical_number(text, match.start()):
            yield "SNILS", match
