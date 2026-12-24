import pytest

from corpdata_simple_anon.engine import Engine
from corpdata_simple_anon.entities import local_mentions, validate_entities
from corpdata_simple_anon.name_forms import full_name_forms
from corpdata_simple_anon.providers import RulesProvider
from corpdata_simple_anon.state import State


@pytest.mark.parametrize("name,form", [
    ("Павел Орлов", "павла орлова"),
    ("Пётр Петров", "петром петровым"),
    ("Лев Сергеев", "льву сергееву"),
    ("Игорь Попов", "игорем поповым"),
    ("Никита Волков", "никиты волкова"),
    ("Илья Соколов", "ильей соколовым"),
    ("Любовь Смирнова", "любови смирновой"),
    ("Ирина Кравец", "ирины кравец"),
    ("Елена Шевченко", "елены шевченко"),
    ("Сергей Коваленко", "сергея коваленко"),
])
def test_inflections_in_both_orders(name, form):
    forms = full_name_forms(name)
    assert forms == full_name_forms(" ".join(reversed(name.split())))
    assert form in forms and " ".join(reversed(form.split())) in forms
    assert all(len(value.split()) == 2 for value in forms)


@pytest.mark.parametrize("name", [
    "Петров Иванов", "Александр Андрей", "Юрий Смирнова", "Анна Орлов", "Саша Шевченко",
    "П. Орлов", "Иван", "Пётр Иванович Орлов", "John Smith", "Павел BANK-123",
])
def test_no_forms_for_ambiguous_or_incomplete_name(name):
    assert not full_name_forms(name)


def test_model_canonicalization_requires_matching_case_and_both_words():
    for value, uncertain in [("Орлову Павлу", False), ("Павлу Орлова", True), ("Орлову", True)]:
        row = {"kind": "PERSON", "text": value, "canonical": "Павел Орлов", "confidence": "high"}
        [result] = validate_entities({"entities": [row]}, value)
        assert result.uncertain == uncertain


@pytest.mark.parametrize("label,phone", [
    ("Телефон: ", "(495) 123-45-67"), ("тел. ", "916 555 01 22"), ("mobile=", "4951234567"),
    ("Звонить по номеру ", "8-800-555-35-35"), ("WhatsApp: ", "8 701 123 45 67"),
    ("моб.: ", "8 (727) 345-67-89"), ("Phone: ", "+44 20 7946 0958"),
    ("тел: ", "8 (999) 123-45-67"),
])
def test_labeled_number_excludes_label_and_does_not_duplicate_regex(label, phone):
    text = label + phone + "; BANK-123"
    [(a, b, mention)] = local_mentions(text)
    assert mention.kind == "PHONE" and text[a:b] == mention.text == phone


@pytest.mark.parametrize("text", [
    "Телефон: не указан; заказ 4951234567", "телефон: 0000000000", "tel: 4951234567890123",
    "телефон: BANK-79165550122", "телефон: USER_ID_912345678901", "тел: 2026.01.01",
    "телефон: номер задачи 9165550122", "телефон: 7707083893", "телефон: 4951234567@example.org",
    "4951234567", "916 555 01 22", "версия 7.701.123.45.67", "телефон\n␞\n4951234567",
])
def test_local_numbers_need_nearby_context_and_do_not_override_other_entities(text):
    assert not any(m.kind == "PHONE" for _, _, m in local_mentions(text))


def test_known_names_and_numbers_do_not_mask_keys_or_merge_ambiguous_accounts(tmp_path):
    with State(tmp_path / "state") as state:
        person = state.observe_user("youtrack", "one", "1", "Лев Сергеев")
        engine = Engine(state, RulesProvider())
        token = state.entity(person)["token"]
        assert engine.clean("Льву Сергееву, тел.: 4951234567") == f"{token}, тел.: PHONE_REDACTED"
        text = "Лев, BANK-4951234567, issue: 4951234567, USER_ID_912345678901"
        assert engine.clean(text) == text
        state.observe_user("youtrack", "one", "2", "Сергеев Лев")
        assert engine.clean("Льву Сергееву") == "Льву Сергееву"
