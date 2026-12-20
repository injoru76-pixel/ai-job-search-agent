# resume_parser.py
"""
Резюме пользователя: хранится в локальном resume.json (исключён из git) и редактируется
только из веб-интерфейса.

* Если файла нет — резюме считается пустым (никаких встроенных профилей нет).
* Поддерживается и структурированная форма, и произвольный JSON/текст, загруженный пользователем.
* Файл никогда не перезаписывается автоматически.
"""
import json
import os
import tempfile
from typing import Any, Dict, List, Optional

from config_manager import RESUME_PATH

FORM_FIELDS = ["name", "desired_role", "experience", "skills", "location", "salary_expectation", "notes"]


class ResumeError(Exception):
    """Проблема с resume.json (битый JSON / не тот формат)."""


def empty_resume() -> Dict[str, Any]:
    return {"name": "", "desired_role": "", "experience": "", "skills": [], "location": "",
            "salary_expectation": "", "notes": "", "raw_text": ""}


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, dict):
        return [f"{k}: {v}" for k, v in value.items() if v]
    if isinstance(value, (list, tuple, set)):
        out = []
        for v in value:
            if isinstance(v, dict):
                out.append(", ".join(f"{k}: {x}" for k, x in v.items() if x))
            elif v is not None and str(v).strip():
                out.append(str(v).strip())
        return out
    return [str(value)]


def skills_to_list(value: Any) -> List[str]:
    if isinstance(value, str):
        parts = [p.strip(" •-\t") for p in value.replace(";", ",").replace("\n", ",").split(",")]
        return [p for p in parts if p]
    return _as_list(value)


def load_resume(path: str = RESUME_PATH) -> Dict[str, Any]:
    """Возвращает данные резюме. Нет файла → пустой словарь. Битый JSON → ResumeError."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise ResumeError(f"Ошибка в resume.json: строка {e.lineno}, позиция {e.colno} — {e.msg}. Файл не изменён.") from e
    except UnicodeDecodeError as e:
        raise ResumeError("resume.json сохранён не в UTF-8. Пересохраните файл в кодировке UTF-8.") from e
    if isinstance(data, str):
        data = {"raw_text": data}
    if not isinstance(data, dict):
        raise ResumeError("resume.json должен содержать JSON-объект { ... }")
    return data


def save_resume(data: Dict[str, Any], path: str = RESUME_PATH) -> Dict[str, Any]:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="resume_", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return data


def clear_resume(path: str = RESUME_PATH) -> None:
    if os.path.exists(path):
        os.remove(path)


def import_resume_text(text: str, filename: str = "", base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Импорт из .json / .txt / .md или вставленного текста.
    JSON-объект сохраняется как есть (структура пользователя сохраняется),
    обычный текст кладётся в поле raw_text.
    """
    text = (text or "").lstrip("\ufeff").strip()
    if not text:
        raise ResumeError("Пустой текст резюме")
    looks_json = filename.lower().endswith(".json") or text[:1] in "{[\""
    if looks_json:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            if filename.lower().endswith(".json"):
                raise ResumeError(f"Файл не является корректным JSON: {e}") from e
            data = None
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            return {"raw_text": "\n".join(_as_list(data))}
        if isinstance(data, str):
            return {"raw_text": data}
    result = dict(base or {})
    result["raw_text"] = text
    return result


def resume_to_form(data: Dict[str, Any]) -> Dict[str, str]:
    d = data or {}
    skills = skills_to_list(d.get("skills")) + [s for s in _as_list(d.get("technologies")) if s not in skills_to_list(d.get("skills"))]
    exp = d.get("experience")
    if isinstance(exp, (list, tuple)):
        exp_text = "\n".join(_as_list(exp))
    else:
        exp_text = str(exp or d.get("summary") or d.get("about") or "")
    return {
        "name": str(d.get("name") or d.get("full_name") or ""),
        "desired_role": str(d.get("desired_role") or d.get("current_position") or d.get("position") or ""),
        "experience": exp_text,
        "skills": ", ".join(skills),
        "location": str(d.get("location") or ""),
        "salary_expectation": str(d.get("salary_expectation") or ""),
        "notes": str(d.get("notes") or ""),
    }


def form_to_resume(form: Dict[str, Any], existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Переносит поля формы в резюме, сохраняя прочие поля (например, импортированный raw_text)."""
    data = dict(existing or {})
    data["name"] = str(form.get("name") or "").strip()
    data["desired_role"] = str(form.get("desired_role") or "").strip()
    data["experience"] = str(form.get("experience") or "").strip()
    data["skills"] = skills_to_list(form.get("skills"))
    data["location"] = str(form.get("location") or "").strip()
    data["salary_expectation"] = str(form.get("salary_expectation") or "").strip()
    data["notes"] = str(form.get("notes") or "").strip()
    return data


def is_resume_empty(data: Optional[Dict[str, Any]]) -> bool:
    if not data:
        return True
    return not build_profile(data, allow_empty_marker=False).strip()


KNOWN_KEYS = {"name", "full_name", "desired_role", "current_position", "position", "years_of_experience", "experience",
              "summary", "about", "specializations", "skills", "technologies", "key_achievements", "achievements",
              "education", "awards", "salary_expectation", "location", "ready_to_relocate", "ready_for_business_trips",
              "languages", "portfolio", "notes", "raw_text", "phone", "email", "contacts", "contact", "telegram"}


def build_profile(d: Dict[str, Any], allow_empty_marker: bool = True) -> str:
    """Полный текстовый профиль кандидата для AI (контакты не включаются)."""
    d = d or {}
    lines: List[str] = []
    role = d.get("desired_role") or d.get("current_position") or d.get("position")
    if role:
        lines.append(f"Желаемая должность: {role}")
    if d.get("years_of_experience"):
        lines.append(f"Общий опыт: {d.get('years_of_experience')} лет")
    exp = d.get("experience")
    if isinstance(exp, str) and exp.strip():
        lines.append("Опыт и о себе:\n" + exp.strip())
    elif isinstance(exp, (list, tuple)):
        exp_lines = []
        for e in exp:
            if isinstance(e, dict):
                parts = [str(e.get("title") or "").strip()]
                if e.get("company"):
                    parts.append(f"— {e['company']}")
                if e.get("years"):
                    parts.append(f"({e['years']})")
                line = " ".join(p for p in parts if p)
                details = e.get("description") or e.get("responsibilities") or e.get("achievements")
                if details:
                    line += ": " + "; ".join(_as_list(details))[:600]
                exp_lines.append(f"  • {line}")
            elif e:
                exp_lines.append(f"  • {e}")
        if exp_lines:
            lines.append("Опыт работы:\n" + "\n".join(exp_lines))
    for key in ("summary", "about"):
        if d.get(key) and not (isinstance(exp, str) and str(d.get(key)).strip() == exp.strip()):
            lines.append(f"О себе: {d.get(key)}")
    if _as_list(d.get("specializations")):
        lines.append("Специализации: " + ", ".join(_as_list(d.get("specializations"))))
    skills = skills_to_list(d.get("skills"))
    if skills:
        lines.append("Навыки: " + ", ".join(skills))
    if _as_list(d.get("technologies")):
        lines.append("Инструменты и технологии: " + ", ".join(_as_list(d.get("technologies"))))
    achievements = _as_list(d.get("key_achievements") or d.get("achievements"))
    if achievements:
        lines.append("Ключевые достижения:\n" + "\n".join(f"  • {a}" for a in achievements))
    if d.get("education"):
        lines.append("Образование: " + "; ".join(_as_list(d.get("education"))))
    if _as_list(d.get("awards")):
        lines.append("Награды: " + ", ".join(_as_list(d.get("awards"))))
    if str(d.get("salary_expectation") or "").strip():
        lines.append(f"Зарплатные ожидания: {str(d.get('salary_expectation')).strip()}")
    if d.get("location"):
        lines.append(f"Локация / формат работы: {d.get('location')}")
    relocate = _as_list(d.get("ready_to_relocate"))
    if relocate:
        lines.append("Готов к переезду: " + ", ".join(relocate))
    if "ready_for_business_trips" in d:
        lines.append("Командировки: " + ("готов" if d.get("ready_for_business_trips") else "не готов"))
    if d.get("languages"):
        lines.append("Языки: " + ", ".join(_as_list(d.get("languages"))))
    if d.get("portfolio"):
        lines.append(f"Портфолио: {d.get('portfolio')}")
    if d.get("notes"):
        lines.append(f"Дополнительно: {d.get('notes')}")
    if d.get("raw_text"):
        lines.append("Текст резюме:\n" + str(d.get("raw_text")).strip())
    # прочие поля произвольного JSON пользователя
    for k, v in d.items():
        if k not in KNOWN_KEYS and v not in (None, "", [], {}):
            vals = _as_list(v)
            if vals:
                lines.append(f"{k}: " + "; ".join(vals)[:1500])
    if not lines and allow_empty_marker:
        return "Резюме не заполнено."
    return "\n".join(lines)


class ResumeParser:
    def __init__(self, resume_path: str = RESUME_PATH):
        self.resume_path = resume_path
        self.resume_data = load_resume(resume_path)

    @property
    def is_empty(self) -> bool:
        return is_resume_empty(self.resume_data)

    @property
    def name(self) -> str:
        return str(self.resume_data.get("name") or self.resume_data.get("full_name") or "").strip()

    def extract_keywords(self) -> List[str]:
        d = self.resume_data
        keywords: List[str] = []
        keywords += _as_list(d.get("specializations"))
        keywords += skills_to_list(d.get("skills"))
        keywords += _as_list(d.get("technologies"))
        for e in d.get("experience") if isinstance(d.get("experience"), list) else []:
            if isinstance(e, dict) and e.get("title"):
                keywords.append(str(e["title"]))
        for key in ("desired_role", "current_position", "position"):
            for part in str(d.get(key) or "").replace(",", "/").split("/"):
                if part.strip():
                    keywords.append(part.strip())
        seen, result = set(), []
        for k in keywords:
            low = k.lower()
            if low not in seen and len(low) >= 2:
                seen.add(low)
                result.append(k)
        return result

    def create_profile(self) -> str:
        name = self.name
        profile = build_profile(self.resume_data)
        return (f"Имя: {name}\n" + profile) if name else profile
