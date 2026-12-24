from __future__ import annotations

import re


def _given(value: str, female: bool):
    if female and value.endswith("а"):
        stem = value[:-1]
        genitive = "и" if stem.endswith(tuple("гкхжчшщ")) else "ы"
        return (value, stem + genitive, stem + "е", stem + "у", stem + "ой", stem + "е")
    if female and value.endswith("я"):
        stem = value[:-1]
        dative = stem + ("и" if value.endswith("ия") else "е")
        return (value, stem + "и", dative, stem + "ю", stem + "ей", dative)

    if not female and value not in {"петр", "павел", "лев"} and re.search(r"[бвгджзклмнпрстфхцчшщ]$", value):
        return (value, value + "а", value + "у", value + "а", value + "ом", value + "е")
    if not female and value.endswith("ий"):
        stem = value[:-2]
        return (value, stem + "ия", stem + "ию", stem + "ия", stem + "ием", stem + "ии")
    if not female and value.endswith("ей"):
        stem = value[:-1]
        return (value, stem + "я", stem + "ю", stem + "я", stem + "ем", stem + "е")
    return None


def _surname(value: str):
    if value.endswith(("ская", "цкая")):
        stem = value[:-2]
        return True, (value, stem + "ой", stem + "ой", stem + "ую", stem + "ой", stem + "ой")
    if value.endswith(("ский", "цкий")):
        stem = value[:-2]
        return False, (value, stem + "ого", stem + "ому", stem + "ого", stem + "им", stem + "ом")
    if value.endswith(("ова", "ева", "ина", "ына")):
        stem = value[:-1]
        return True, (value, stem + "ой", stem + "ой", stem + "у", stem + "ой", stem + "ой")
    if value.endswith(("ов", "ев", "ин", "ын")):
        return False, (value, value + "а", value + "у", value + "а", value + "ым", value + "е")
    return None


def full_name_forms(name: str) -> set[str]:
    parts = " ".join(name.casefold().replace("ё", "е").split()).split()
    if len(parts) != 2 or not all(re.fullmatch(r"[а-я]+", p) for p in parts):
        return set()
    surnames = [(index, _surname(part)) for index, part in enumerate(parts)]
    surnames = [(index, result) for index, result in surnames if result is not None]
    if len(surnames) != 1:
        return set()
    index, (female, surn_forms) = surnames[0]
    given = _given(parts[1 - index], female)
    if given is None:
        return set()
    return {f"{g} {s}" for g, s in zip(given, surn_forms)} | {
        f"{s} {g}" for g, s in zip(given, surn_forms)
    }
