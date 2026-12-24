from __future__ import annotations

import re
from functools import lru_cache

from petrovich.enums import Case, Gender
from petrovich.main import Petrovich

_PETROVICH = Petrovich()
_CASES = (Case.GENITIVE, Case.DATIVE, Case.ACCUSATIVE, Case.INSTRUMENTAL, Case.PREPOSITIONAL)
# Petrovich inflects a known name; it does not identify which word is the surname.
# Only use these given names as extra evidence for ambiguous endings (e.g. Ирина)
# or surnames that give no grammatical gender (e.g. Коваленко).
_MALE = frozenset(
    "александр алексей андрей антон виктор владимир дмитрий евгений иван игорь илья "
    "константин лев михаил никита николай павел петр сергей юрий".split()
)
_FEMALE = frozenset(
    "александра алина анна валентина вера галина дарья евгения екатерина елена ирина "
    "любовь марина мария надежда наталья нина ольга полина светлана татьяна юлия".split()
)


def _surname_gender(word: str):
    if word.endswith(("ская", "цкая", "ова", "ева", "ина", "ына")):
        return Gender.FEMALE
    if word.endswith(("ский", "цкий", "ов", "ев", "ин", "ын")):
        return Gender.MALE
    return None


def _resolve(given: str, surname: str):
    if surname in _MALE or surname in _FEMALE:
        return None
    gender = _surname_gender(surname)
    known = Gender.MALE if given in _MALE else Gender.FEMALE if given in _FEMALE else None
    if not gender:
        if surname.endswith(("ко", "ук", "юк", "ец", "ых", "их", "швили", "дзе")):
            return known
        if surname.endswith(("ый", "ой")) and known == Gender.MALE:
            return known
        return None
    if known:
        return gender if gender == known else None
    if _surname_gender(given):
        return None
    if gender == Gender.FEMALE and given.endswith(("а", "я")):
        return gender
    if gender == Gender.MALE and given.endswith(tuple("бвгджзйклмнпрстфхцчшщь")):
        return gender
    return None


@lru_cache(maxsize=1024)
def _forms(given: str, surname: str, gender: str) -> frozenset[str]:
    pairs = [(given, surname)]
    for case in _CASES:
        first = _PETROVICH.firstname(given, case, gender)
        # Petrovich 2 leaves some male names in -а unchanged (e.g. Никита).
        if first == given and given.endswith("а") and gender == Gender.MALE:
            first = _PETROVICH.firstname(given, case, Gender.FEMALE)
        pairs.append((first, _PETROVICH.lastname(surname, case, gender)))
    return frozenset(form.replace("ё", "е") for g, s in pairs for form in (f"{g} {s}", f"{s} {g}"))


def full_name_forms(name: str) -> set[str]:
    parts = name.casefold().replace("ё", "е").split()
    if len(parts) != 2 or not all(re.fullmatch(r"[а-я]{2,64}", p) for p in parts):
        return set()
    first, second = parts
    forward, reverse = _resolve(first, second), _resolve(second, first)
    if bool(forward) == bool(reverse):
        return set()
    if forward:
        return set(_forms(first, second, forward))
    return set(_forms(second, first, reverse))
