# config_manager.py
"""
Единое место для настроек агента.

* Все пути считаются от папки проекта (BASE_DIR), поэтому агент одинаково работает
  при запуске вручную и из Планировщика Windows (где текущая папка другая).
* config.json хранит пользовательские настройки и НЕ входит в репозиторий.
* Все источники, запросы и ключевые слова по умолчанию ПУСТЫЕ: каждый пользователь
  добавляет свои прямо в веб-интерфейсе.
"""
import copy
import json
import os
import re
import sys
import tempfile
from typing import Any, Dict, List, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
ENV_PATH = os.path.join(BASE_DIR, ".env")
RESUME_PATH = os.path.join(BASE_DIR, "resume.json")
REPORTS_DIR = os.path.join(BASE_DIR, "reports")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
DB_PATH = os.path.join(BASE_DIR, "jobs_history.db")
HH_SESSION_DIR = os.path.join(BASE_DIR, "hh_session")

HH_SOURCE = "HH.ru"
TG_SOURCE = "Telegram-каналы"
OTHER_SOURCES = [
    "Habr Career",
    "SuperJob",
    "Avito",
    "TrudVsem.ru",
    "Rabota.ru",
    "Prepropost.ru",
    "Careerist",
    "JobCareer",
    "JobInMoscow",
]
ALL_SOURCES = [HH_SOURCE, TG_SOURCE] + OTHER_SOURCES

KEYWORD_FIELDS = ("keywords_high", "keywords_medium", "keywords_exclude")

DEFAULT_CONFIG: Dict[str, Any] = {
    # --- Источники (всё пусто и выключено, пока пользователь не настроит) ---
    "enabled_sources": {name: False for name in ALL_SOURCES},
    "search_queries": [],             # поисковые запросы HH.ru
    "other_queries": [],              # запросы для остальных сайтов; пусто = использовать запросы HH.ru
    "region": {"city": "", "hh_area": 113},   # 113 — вся Россия
    "hh_remote_only": False,
    "hh_pages": 2,
    "hh_use_playwright_fallback": True,
    "max_queries_per_source": 6,
    "telegram_channels": [],
    "telegram_days": 30,
    "telegram_pages_per_channel": 3,
    "telegram_filter_keywords": True,
    # --- Ключевые слова для оценки ---
    "keywords_high": [],
    "keywords_medium": [],
    "keywords_exclude": [],
    # --- AI ---
    "ai_provider": "auto",
    "ai_model": "",
    "ai_fallback_models": "",
    "openai_base_url": "https://api.openai.com/v1",
    "ai_limit": 40,
    "batch_size": 6,
    "ai_pause_seconds": 1.5,
    "ai_ssl_verify": True,
    "min_keyword_score_for_ai": 15,
    "keyword_weight": 0.4,
    "min_match_score": 60,
    "fetch_full_descriptions": True,
    "reevaluate_old": False,
    # --- Автозапуск и уведомления ---
    "scheduler_enabled": False,
    "scheduler_time": "09:00",
    "telegram_enabled": False,
}


def setup_console_utf8() -> None:
    """Не даём print() с эмодзи падать в консоли/логе Windows (cp1251/cp866)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _merge(defaults: Dict[str, Any], user: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(defaults)
    for key, value in (user or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


# ------------------------------------------------------------------ нормализация
def split_list(value: Any) -> List[str]:
    """Строка (по строкам/запятым/;) или список → список непустых строк без дублей."""
    if value is None:
        return []
    if isinstance(value, str):
        items = re.split(r"[\n;,]+", value)
    elif isinstance(value, (list, tuple, set)):
        items = []
        for v in value:
            items += re.split(r"[\n;]+", str(v)) if isinstance(v, str) else [str(v)]
    else:
        items = [str(value)]
    out, seen = [], set()
    for it in items:
        s = str(it).strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def normalize_tg_channel(value: str) -> Optional[str]:
    """'@name', 'name', 'https://t.me/name', 't.me/s/name', 'https://t.me/name/123' → 'name' или None."""
    v = str(value or "").strip()
    if not v:
        return None
    m = re.search(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?([A-Za-z0-9_]{3,})", v, re.I)
    if m:
        name = m.group(1)
    else:
        m = re.fullmatch(r"@?([A-Za-z0-9_]{3,})", v)
        if not m:
            return None
        name = m.group(1)
    if name.lower() in ("s", "joinchat", "share", "addstickers"):
        return None
    return name


def _sanitize(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Приводим типы, чтобы кривой config.json не ронял агента."""
    def as_int(name, lo, hi):
        try:
            cfg[name] = max(lo, min(hi, int(cfg[name])))
        except Exception:
            cfg[name] = DEFAULT_CONFIG[name]

    def as_float(name, lo, hi):
        try:
            cfg[name] = max(lo, min(hi, float(cfg[name])))
        except Exception:
            cfg[name] = DEFAULT_CONFIG[name]

    as_int("ai_limit", 0, 500)
    as_int("batch_size", 1, 15)
    as_int("min_match_score", 0, 100)
    as_int("hh_pages", 1, 10)
    as_int("telegram_days", 1, 365)
    as_int("telegram_pages_per_channel", 1, 20)
    as_int("max_queries_per_source", 1, 50)
    as_int("min_keyword_score_for_ai", 0, 100)
    as_float("keyword_weight", 0.0, 1.0)
    as_float("ai_pause_seconds", 0.0, 60.0)

    for name in ("search_queries", "other_queries") + KEYWORD_FIELDS:
        cfg[name] = split_list(cfg.get(name))

    channels, seen = [], set()
    raw_channels = cfg.get("telegram_channels")
    if isinstance(raw_channels, str):
        raw_channels = re.split(r"[\n,;\s]+", raw_channels)
    for c in raw_channels if isinstance(raw_channels, list) else []:
        name = normalize_tg_channel(c)
        if name and name.lower() not in seen:
            seen.add(name.lower())
            channels.append(name)
    cfg["telegram_channels"] = channels

    region = cfg.get("region") if isinstance(cfg.get("region"), dict) else {}
    try:
        region["hh_area"] = int(region.get("hh_area", 113))
    except Exception:
        region["hh_area"] = 113
    region["city"] = str(region.get("city") or "")
    cfg["region"] = region

    sources = cfg.get("enabled_sources") if isinstance(cfg.get("enabled_sources"), dict) else {}
    cfg["enabled_sources"] = {name: bool(sources.get(name, False)) for name in ALL_SOURCES}

    t = str(cfg.get("scheduler_time") or "09:00").strip()
    try:
        hh, mm = t.split(":")[:2]
        cfg["scheduler_time"] = f"{max(0, min(23, int(hh))):02d}:{max(0, min(59, int(mm))):02d}"
    except Exception:
        cfg["scheduler_time"] = "09:00"
    for flag in ("scheduler_enabled", "telegram_enabled", "reevaluate_old", "fetch_full_descriptions",
                 "telegram_filter_keywords", "hh_use_playwright_fallback", "ai_ssl_verify", "hh_remote_only"):
        cfg[flag] = bool(cfg.get(flag))
    for text in ("ai_provider", "ai_model", "ai_fallback_models", "openai_base_url"):
        cfg[text] = str(cfg.get(text) or "").strip()
    if not cfg["ai_provider"]:
        cfg["ai_provider"] = "auto"
    if not cfg["openai_base_url"]:
        cfg["openai_base_url"] = DEFAULT_CONFIG["openai_base_url"]
    cfg.pop("candidate_name", None)
    return cfg


def load_config(path: str = CONFIG_PATH) -> Dict[str, Any]:
    """Читает config.json. Если файла нет — возвращает пустые настройки и НИЧЕГО не создаёт."""
    user_cfg: Dict[str, Any] = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                user_cfg = json.load(f)
            if not isinstance(user_cfg, dict):
                user_cfg = {}
        except Exception as e:
            print(f"⚠️ config.json повреждён ({e}), использую пустые настройки по умолчанию")
            user_cfg = {}
    return _sanitize(_merge(DEFAULT_CONFIG, user_cfg))


def save_config(cfg: Dict[str, Any], path: str = CONFIG_PATH) -> Dict[str, Any]:
    """Атомарная запись: сначала во временный файл, потом замена."""
    cfg = _sanitize(_merge(DEFAULT_CONFIG, cfg))
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="config_", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return cfg


# ------------------------------------------------------------------ операции со списками (для веб-интерфейса)
def add_item(cfg: Dict[str, Any], field: str, value: str) -> bool:
    """Добавляет значение в список настроек. Для telegram_channels нормализует имя. True, если добавлено."""
    if field == "telegram_channels":
        name = normalize_tg_channel(value)
        if not name:
            return False
        items = [c.lower() for c in cfg.get(field, [])]
        if name.lower() in items:
            return False
        cfg.setdefault(field, []).append(name)
        return True
    added = False
    for v in split_list(value) if field in KEYWORD_FIELDS else [str(value or "").strip()]:
        if not v:
            continue
        if v.lower() not in [x.lower() for x in cfg.get(field, [])]:
            cfg.setdefault(field, []).append(v)
            added = True
    return added


def remove_item(cfg: Dict[str, Any], field: str, value: str) -> bool:
    items = cfg.get(field, [])
    for i, v in enumerate(items):
        if str(v).lower() == str(value).lower():
            del items[i]
            return True
    return False


def active_sources(cfg: Dict[str, Any]) -> List[str]:
    """Включённые источники, у которых есть что искать (запросы / каналы)."""
    en = cfg.get("enabled_sources") or {}
    out = []
    if en.get(HH_SOURCE) and cfg.get("search_queries"):
        out.append(HH_SOURCE)
    if en.get(TG_SOURCE) and cfg.get("telegram_channels"):
        out.append(TG_SOURCE)
    other_q = cfg.get("other_queries") or cfg.get("search_queries")
    for name in OTHER_SOURCES:
        if en.get(name) and (other_q or name == "Prepropost.ru"):
            out.append(name)
    return out


def ensure_dirs() -> None:
    os.makedirs(REPORTS_DIR, exist_ok=True)
    os.makedirs(LOGS_DIR, exist_ok=True)


def load_env() -> bool:
    """Подхватывает .env из папки проекта (существующие переменные окружения не перетирает)."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return False
    return bool(load_dotenv(ENV_PATH, override=False))
