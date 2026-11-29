"""Поля данных документов по-русски: для текстов пользователю (черновик изменения, причины
«не проверено»). Поле без названия показывается как есть."""

from typing import Any

FIELD_TITLES = {
    # РПД и РПП
    "title": "название",
    "discipline_code": "код дисциплины",
    "credits": "трудоёмкость, з.е.",
    "goals": "цели дисциплины",
    "annotation": "аннотация",
    "prerequisites": "пререквизиты",
    "competences": "компетенции",
    "indicators": "индикаторы",
    "learning_outcomes": "результаты обучения",
    "assessments": "связи с оценочными средствами",
    "control_materials": "тексты оценочных материалов",
    "control_forms": "формы контроля",
    "workload_table": "таблица трудоёмкости",
    "topic_hours": "темы и часы",
    "active_forms": "активные формы занятий",
    "grade_scales": "шкала оценивания",
    "developers": "разработчики",
    "practice": "сведения о практике",
    "program": "сведения о программе",
    "languages": "языки обучения",
    # элементы списков
    "code": "код",
    "name": "название",
    "text": "текст",
    "kind": "вид",
    "group": "группа",
    "competence_code": "код компетенции",
    "competence_codes": "коды компетенций",
    "indicator_code": "код индикатора",
    "indicator_text": "индикатор",
    "materials": "оценочные средства",
    "semester": "семестр",
    "is_total": "итоговая строка",
    "study_form": "форма обучения",
    "trajectory": "траектория",
    "profile": "профиль",
    "contact_hours": "контактная работа, ч",
    "self_study_hours": "самостоятельная работа, ч",
    "hours": "часы",
    "topic": "тема",
    "grade": "оценка",
    "condition": "условие",
    "degree": "учёная степень",
    "position": "должность",
    "contacts": "контакты",
    "type": "тип",
    "control": "форма контроля",
    "block": "блок",
    "number": "номер",
    # учебный план, характеристика, ЦКМВ, матрица
    "entries": "строки учебного плана",
    "final_attestation": "ГИА",
    "direction": "направление",
    "direction_code": "код направления",
    "mission": "миссия",
    "duration": "срок обучения",
    "qualification": "квалификация",
    "activities": "виды деятельности",
    "roles": "профессиональные роли",
    "rows": "строки",
    "discipline": "дисциплина",
}

# поле элемента списка, которое в этом списке называется иначе: «список.поле»
_IN_LIST = {
    "developers.name": "ФИО",
    "developers.title": "учёное звание",
    "topic_hours.name": "тема",
    "entries.name": "дисциплина",
}

# списки, элементы которых — строки таблиц документа
_TABLES = {
    "workload_table",
    "topic_hours",
    "developers",
    "assessments",
    "grade_scales",
    "entries",
    "rows",
    "final_attestation",
}


def field_title(name: str, within: str = "") -> str:
    return _IN_LIST.get(f"{within}.{name}") or FIELD_TITLES.get(name, name)


def path_title(path: str) -> str:
    """Путь правки по-русски: «workload_table/0/semester» → «таблица трудоёмкости, строка 1,
    семестр»."""
    parts: list[str] = []
    previous = ""
    for part in path.strip("/").split("/"):
        if part.isdigit():
            parts.append(f"{'строка' if previous in _TABLES else '№'} {int(part) + 1}")
        else:
            parts.append(field_title(part, previous))
            previous = part
    return ", ".join(p.replace("№ ", "№") for p in parts)


def value_text(value: Any, within: str = "") -> str:
    """Значение для пользователя: элемент списка `within` — поля по-русски, без источника и
    пустых."""
    if value is None or value == "" or value == []:
        return "не указано"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, list):
        return ", ".join(value_text(v, within) for v in value)
    if isinstance(value, dict):
        items = [
            f"{field_title(k, within)}: {value_text(v, k)}"
            for k, v in value.items()
            if k != "source" and v not in (None, "", [], {})
        ]
        return "; ".join(items) or "не указано"
    return str(value)
