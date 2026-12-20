# tests/test_oss_agent.py — проверки чистого Open Source-старта, настройки из веб-интерфейса и приватности
import json
import os
import py_compile
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

MODULES = ["config_manager", "env_store", "resume_parser", "matching_agent", "ai_client", "db", "job_scraper",
           "main_agent", "hh_utils", "hh_parser_sync", "telegram_notifier", "scheduler_manager", "run_scheduled"]


@pytest.fixture
def clean(tmp_path, monkeypatch):
    """Копия проекта без .env / resume.json / config.json / базы — холодный старт."""
    dst = tmp_path / "proj"
    dst.mkdir()
    for name in os.listdir(ROOT):
        if name.endswith((".py", ".bat", ".txt", ".ini")):
            shutil.copy2(os.path.join(ROOT, name), dst / name)
    monkeypatch.chdir(dst)
    monkeypatch.syspath_prepend(str(dst))
    for m in MODULES + ["app"]:
        sys.modules.pop(m, None)
    for var in ("XAI_API_KEY", "GROK_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY",
                "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "HH_ACCESS_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    import config_manager as cm
    monkeypatch.setattr(cm, "CONFIG_PATH", str(dst / "config.json"))
    monkeypatch.setattr(cm, "ENV_PATH", str(dst / ".env"))
    monkeypatch.setattr(cm, "RESUME_PATH", str(dst / "resume.json"))
    monkeypatch.setattr(cm, "DB_PATH", str(dst / "jobs_history.db"))
    monkeypatch.setattr(cm, "REPORTS_DIR", str(dst / "reports"))
    monkeypatch.setattr(cm, "LOGS_DIR", str(dst / "logs"))
    yield dst
    for m in MODULES + ["app"]:
        sys.modules.pop(m, None)


def test_cold_start_is_empty(clean):
    import config_manager as cm
    import env_store
    import resume_parser as rp
    cfg = cm.load_config(cm.CONFIG_PATH)
    assert not os.path.exists(cm.CONFIG_PATH)          # ничего не создаётся само
    assert cfg["search_queries"] == [] and cfg["telegram_channels"] == [] and cfg["other_queries"] == []
    assert cfg["keywords_high"] == cfg["keywords_medium"] == cfg["keywords_exclude"] == []
    assert not any(cfg["enabled_sources"].values())
    assert cm.active_sources(cfg) == []
    assert rp.load_resume(cm.RESUME_PATH) == {}
    p = rp.ResumeParser(cm.RESUME_PATH)
    assert p.is_empty and p.create_profile()
    for name in env_store.SECRET_VARS:
        assert not env_store.is_configured(name, cm.ENV_PATH)
    from ai_client import PROVIDER_NAMES, get_env_key
    assert all(get_env_key(p_)[0] is None for p_ in PROVIDER_NAMES)
    from job_scraper import JobScraper
    s = JobScraper(cfg)
    assert s.queries == [] and s.scrape_hh_ru() == []
    jobs, stats = s.scrape_all()
    assert jobs == [] and stats == {}


def test_env_store_save_load_mask(clean):
    import config_manager as cm
    import env_store
    path = cm.ENV_PATH
    env_store.update_env({"XAI_API_KEY": "xai-secret-value-9876", "AI_PROVIDER": "Grok (xAI)"}, path)
    env_store.update_env({"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "555"}, path)
    data = env_store.read_env(path)
    assert data["XAI_API_KEY"] == "xai-secret-value-9876" and data["TELEGRAM_CHAT_ID"] == "555"
    assert os.environ["XAI_API_KEY"] == "xai-secret-value-9876"
    st = env_store.status(path=path)
    assert st["XAI_API_KEY"]["configured"] and st["XAI_API_KEY"]["masked"] == "••••9876"
    assert "secret" not in st["XAI_API_KEY"]["masked"]
    assert not st["GEMINI_API_KEY"]["configured"]
    # обновление одного ключа не трогает остальные
    env_store.update_env({"XAI_API_KEY": "new-key-0000"}, path)
    assert env_store.read_env(path)["TELEGRAM_BOT_TOKEN"] == "123:abc"
    # удаление
    env_store.update_env({"XAI_API_KEY": None}, path)
    assert "XAI_API_KEY" not in env_store.read_env(path) and "XAI_API_KEY" not in os.environ
    assert env_store.read_env(path)["AI_PROVIDER"] == "Grok (xAI)"


def test_resume_form_and_import(clean):
    import config_manager as cm
    import resume_parser as rp
    path = cm.RESUME_PATH
    data = rp.form_to_resume({"name": "Alex", "desired_role": "Python Backend Developer",
                              "experience": "5 years of APIs", "skills": "Python, Django\nPostgreSQL",
                              "location": "Remote", "salary_expectation": "negotiable", "notes": "short letters"})
    rp.save_resume(data, path)
    loaded = rp.load_resume(path)
    assert loaded["skills"] == ["Python", "Django", "PostgreSQL"]
    form = rp.resume_to_form(loaded)
    assert form["desired_role"] == "Python Backend Developer" and "Django" in form["skills"]
    prof = rp.ResumeParser(path).create_profile()
    assert "Python Backend Developer" in prof and "Remote" in prof and "Alex" in prof
    assert "Python" in rp.ResumeParser(path).extract_keywords()

    # импорт текста
    imp = rp.import_resume_text("Marketing manager with 7 years in B2B.", "cv.txt")
    assert imp["raw_text"].startswith("Marketing manager")
    assert "Marketing manager" in rp.build_profile(imp)
    # импорт JSON сохраняет структуру
    impj = rp.import_resume_text(json.dumps({"desired_role": "Data Analyst", "skills": ["SQL"]}), "cv.json")
    assert impj["desired_role"] == "Data Analyst"
    with pytest.raises(rp.ResumeError):
        rp.import_resume_text("{broken", "cv.json")
    with pytest.raises(rp.ResumeError):
        rp.import_resume_text("   ")
    rp.clear_resume(path)
    assert not os.path.exists(path) and rp.ResumeParser(path).is_empty


def test_sources_and_keywords_management(clean):
    import config_manager as cm
    cfg = cm.load_config(cm.CONFIG_PATH)
    assert cm.add_item(cfg, "search_queries", "python developer")
    assert not cm.add_item(cfg, "search_queries", "Python Developer")   # дубль без учёта регистра
    assert cm.add_item(cfg, "search_queries", "data analyst")
    for raw, expect in [("@chan_one", "chan_one"), ("chan_two", "chan_two"),
                        ("https://t.me/chan_three", "chan_three"), ("t.me/s/chan_four", "chan_four"),
                        ("https://t.me/chan_five/123", "chan_five")]:
        assert cm.normalize_tg_channel(raw) == expect
        assert cm.add_item(cfg, "telegram_channels", raw)
    assert not cm.add_item(cfg, "telegram_channels", "@CHAN_ONE")
    assert not cm.add_item(cfg, "telegram_channels", "not a channel!!")
    assert cm.add_item(cfg, "keywords_high", "Python, Django; FastAPI")
    assert cm.add_item(cfg, "keywords_exclude", "intern")
    cfg["enabled_sources"]["HH.ru"] = True
    cfg["enabled_sources"]["Telegram-каналы"] = True
    saved = cm.save_config(cfg, cm.CONFIG_PATH)
    again = cm.load_config(cm.CONFIG_PATH)
    assert again["search_queries"] == ["python developer", "data analyst"]
    assert again["telegram_channels"] == ["chan_one", "chan_two", "chan_three", "chan_four", "chan_five"]
    assert again["keywords_high"] == ["Python", "Django", "FastAPI"]
    assert cm.active_sources(again) == ["HH.ru", "Telegram-каналы"]
    assert cm.remove_item(again, "search_queries", "data analyst")
    assert cm.remove_item(again, "telegram_channels", "chan_two")
    cm.save_config(again, cm.CONFIG_PATH)
    final = cm.load_config(cm.CONFIG_PATH)
    assert final["search_queries"] == ["python developer"] and "chan_two" not in final["telegram_channels"]
    # битый config.json не роняет
    (clean / "config.json").write_text("{broken", encoding="utf-8")
    assert cm.load_config(cm.CONFIG_PATH)["search_queries"] == []


def test_keyword_scoring_for_arbitrary_profession(clean):
    from matching_agent import build_keywords, keyword_score, matches_any
    cfg = {"keywords_high": ["Python Backend Developer", "Python"], "keywords_medium": ["Django", "PostgreSQL"],
           "keywords_exclude": ["intern", "стажер"]}
    kw = build_keywords(cfg)
    good = keyword_score({"title": "Python Backend Developer", "description": "Django, PostgreSQL"}, kw)
    mid = keyword_score({"title": "Backend engineer", "description": "We use Django and PostgreSQL"}, kw)
    bad = keyword_score({"title": "Sales manager", "description": "selling"}, kw)
    intern = keyword_score({"title": "Python Backend Developer Intern", "description": ""}, kw)
    assert good > mid > bad and intern <= 5 and good >= 60
    # другая профессия
    mk = build_keywords({"keywords_high": ["маркетолог"], "keywords_medium": ["SMM"], "keywords_exclude": []})
    assert keyword_score({"title": "Маркетолог в IT", "description": "SMM"}, mk) > \
        keyword_score({"title": "Python developer", "description": ""}, mk)
    # без ключевых слов — из резюме; совсем без всего — нейтрально
    assert build_keywords({}, ["SQL"])["medium"] == ["SQL"]
    assert keyword_score({"title": "Anything"}, {}) == 50
    assert matches_any("anything", []) and not matches_any("sales", ["python"])
    assert matches_any("Senior Python developer", ["python"])


def test_pipeline_db_and_reports_without_resume(clean, monkeypatch):
    import config_manager as cm
    import db as dbm
    import main_agent as ma
    monkeypatch.setattr(dbm, "DB_PATH", cm.DB_PATH)
    monkeypatch.setattr(ma, "REPORTS_DIR", cm.REPORTS_DIR)
    monkeypatch.setattr(ma, "LAST_RUN_PATH", os.path.join(cm.REPORTS_DIR, "last_run.json"))
    cfg = cm.load_config(cm.CONFIG_PATH)
    cfg["keywords_high"] = ["Python"]
    cfg["fetch_full_descriptions"] = False
    fake = [
        {"title": "Python Developer", "company": "A", "url": "https://hh.ru/vacancy/1", "salary": "", "description": "python", "source": "HH.ru"},
        {"title": "Python Developer", "company": "A", "url": "https://hh.ru/vacancy/1?from=x", "salary": "", "description": "python", "source": "HH.ru"},
        {"title": "Sales", "company": "B", "url": "https://hh.ru/vacancy/2", "salary": "", "description": "", "source": "HH.ru"},
    ]
    monkeypatch.setattr(ma.JobScraper, "scrape_all", lambda self, progress=None: ([dict(j) for j in fake], {"HH.ru": {"count": 3}}))
    db = dbm.JobDB(cm.DB_PATH)
    agent = ma.JobSearchAgent(cfg, ai_client=None, resume_path=cm.RESUME_PATH, db=db, log=lambda *_: None)
    res = agent.run(use_ai=False)
    assert res["raw_count"] == 3 and len(res["jobs"]) == 2      # дубль по URL склеен
    assert res["jobs"][0]["title"] == "Python Developer" and res["new_count"] == 2
    assert os.path.exists(res["reports"]["report"])
    assert os.path.exists(ma.LAST_RUN_PATH)
    res2 = ma.JobSearchAgent(cfg, ai_client=None, resume_path=cm.RESUME_PATH, db=db, log=lambda *_: None).run(use_ai=False)
    assert res2["new_count"] == 0                               # история SQLite помнит вакансии
    assert db.stats()["total"] == 2
    jobs = dbm.dedup_jobs([dict(j) for j in fake])
    assert len(jobs) == 2


def test_cover_letter_prompt_uses_profile(clean):
    from ai_client import AIClient
    c = AIClient.__new__(AIClient)
    captured = {}

    def fake_chat(system, user, json_mode=False, temperature=None):
        captured["system"], captured["user"] = system, user
        return "letter"

    c.chat = fake_chat
    assert c.generate_cover_letter("Желаемая должность: Python Backend Developer", {"title": "Backend"}, "") == "letter"
    assert "Python Backend Developer" in captured["user"]


def test_app_compiles_and_cold_starts_in_ui(clean):
    py_compile.compile(os.path.join(ROOT, "app.py"), doraise=True)
    for name in os.listdir(ROOT):
        if name.endswith(".py"):
            py_compile.compile(os.path.join(ROOT, name), doraise=True)
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(clean / "app.py"), default_timeout=90)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    labels = [t.label for t in at.tabs]
    assert any("Резюме" in l for l in labels) and any("Источники" in l for l in labels) and any("Ключи" in l for l in labels)
    assert any("Источники не добавлены" in w.value for w in at.warning)
    assert not os.path.exists(clean / "config.json")


def test_scheduled_run_cold_start(clean):
    proc = subprocess.run([sys.executable, str(clean / "run_scheduled.py"), "--no-telegram"], cwd=str(clean),
                          capture_output=True, text=True, timeout=120, env={**os.environ, "PYTHONUTF8": "1"})
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ------------------------------------------------------------------ строгий аудит приватности
def _forbidden():
    # Слова собраны из частей, чтобы сам тест не содержал запрещённых строк.
    parts = [
        ("vl", "ad"), ("вл", "ад"), ("sav", "inov"), ("сави", "нов"), ("injo", "ru76@"),
        ("юг", ".кино"), ("б", "кс"), ("bcs", ".ru"), ("мери", "диан"), ("c:\\users", "\\"),
        ("ddd", "work"), ("huggable", "talents"), ("mirkrea", "torov"), ("media", "jobs_ru"), ("uz", "jobs"),
        ("after", " effects"), ("prem", "iere"), ("veg", "as"), ("motion", " design"), ("моуш", "н"),
        ("монт", "аж"), ("продю", "сер"), ("produ", "cer"),
    ]
    return [a + b for a, b in parts]


SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "venv", ".venv"}
TEXT_EXT = (".py", ".md", ".json", ".bat", ".sh", ".txt", ".ini", ".example", ".toml", ".cfg", ".yml", ".yaml")


def test_privacy_audit():
    import re
    bad = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            path = os.path.join(dirpath, fn)
            rel = os.path.relpath(path, ROOT)
            if fn in (".env", "resume.json", "config.json") or fn.endswith((".db", ".log")):
                bad.append(f"личный файл в проекте: {rel}")
                continue
            if not (fn.endswith(TEXT_EXT) or fn in (".gitignore", "LICENSE")):
                continue
            text = open(path, encoding="utf-8", errors="replace").read().lower()
            for word in _forbidden():
                if word == "б" + "кс":
                    if re.search(r"(?<![а-яё])" + word + r"(?![а-яё])", text):
                        bad.append(f"{rel}: {word}")
                elif word in text:
                    bad.append(f"{rel}: {word}")
            # ключи/токены/почта/телефоны
            if re.search(r"xai-[a-z0-9]{16,}", text) or re.search(r"sk-[a-z0-9]{20,}", text) \
                    or re.search(r"aiza[a-z0-9_\-]{20,}", text) or re.search(r"\b\d{8,10}:[a-z0-9_\-]{30,}\b", text):
                bad.append(f"{rel}: похоже на API-ключ/токен")
            if re.search(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", text):
                bad.append(f"{rel}: e-mail")
            if re.search(r"(?<!\d)(?:\+7|8)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?!\d)", text):
                bad.append(f"{rel}: телефон")
    # никаких предзаполненных Telegram-каналов
    import config_manager as cm
    assert cm.DEFAULT_CONFIG["telegram_channels"] == [] and cm.DEFAULT_CONFIG["search_queries"] == []
    assert not bad, bad
