# main_agent.py
"""
Оркестратор: сбор → дедупликация → история (SQLite) → скоринг по словам →
догрузка описаний → пакетная AI-оценка → итоговые баллы → отчёты Excel в reports/.
"""
import json
import os
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import pandas as pd

from ai_client import AIClient
from config_manager import REPORTS_DIR, RESUME_PATH, ensure_dirs, load_config
from db import JobDB, dedup_jobs, job_uid
from job_scraper import JobScraper
from matching_agent import JobMatchingAgent, build_keywords, combine_scores, keyword_score, relevance_terms
from resume_parser import ResumeError, ResumeParser

LAST_RUN_PATH = os.path.join(REPORTS_DIR, "last_run.json")

REPORT_COLUMNS = [
    ("is_new_mark", "Новая"), ("title", "Должность"), ("company", "Компания"),
    ("combined_score", "Итог (%)"), ("ai_score", "AI (%)"), ("keyword_score", "Ключевые слова (%)"),
    ("ai_reason", "Почему такая оценка"), ("ai_missing", "Чего не хватает"), ("salary", "Зарплата"),
    ("source", "Источник"), ("status_label", "Статус"), ("url", "Ссылка"),
]


def _stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d_%H-%M")


def _excel_safe(value: Any) -> Any:
    if isinstance(value, str):
        return value[:32000]
    if isinstance(value, (list, tuple, set)):
        return ", ".join(str(v) for v in value)
    return value


def save_excel(jobs: List[Dict[str, Any]], prefix: str, columns=None) -> Optional[str]:
    """Сохраняет таблицу в reports/<prefix>_YYYY-MM-DD_HH-MM.xlsx. Возвращает путь."""
    ensure_dirs()
    columns = columns or REPORT_COLUMNS
    from db import STATUS_LABELS
    rows = []
    for j in jobs:
        row = {}
        for key, label in columns:
            if key == "is_new_mark":
                row[label] = "🆕" if j.get("is_new") else ""
            elif key == "status_label":
                row[label] = STATUS_LABELS.get(j.get("status") or "new", j.get("status") or "")
            else:
                row[label] = _excel_safe(j.get(key))
        rows.append(row)
    df = pd.DataFrame(rows, columns=[label for _, label in columns])
    path = os.path.join(REPORTS_DIR, f"{prefix}_{_stamp()}.xlsx")
    if os.path.exists(path):  # два запуска в одну минуту — не перезаписываем
        path = path.replace(".xlsx", f"_{datetime.now():%S}.xlsx")
    df.to_excel(path, index=False)
    return path


class JobSearchAgent:
    def __init__(self, config: Optional[Dict[str, Any]] = None, ai_client: Optional[AIClient] = None,
                 resume_path: str = RESUME_PATH, log: Callable[[str], None] = print,
                 progress: Optional[Callable[[float, str], None]] = None, db: Optional[JobDB] = None):
        self.cfg = config or load_config()
        self.log = log or (lambda *_: None)
        self.progress_cb = progress
        try:
            self.resume = ResumeParser(resume_path)      # нет файла = пустое резюме; битый JSON = ResumeError
        except ResumeError:
            raise
        self.profile = self.resume.create_profile()
        resume_kw = self.resume.extract_keywords()
        self.keywords = build_keywords(self.cfg, resume_kw)
        self.cfg = dict(self.cfg)
        self.cfg["relevance_terms"] = relevance_terms(self.cfg, resume_kw)
        self.ai = ai_client
        self.db = db or JobDB()
        self.scraper = JobScraper(self.cfg, log=self.log)
        self.matcher = JobMatchingAgent(ai_client, self.profile, batch_size=self.cfg["batch_size"],
                                        pause_seconds=self.cfg["ai_pause_seconds"],
                                        keyword_weight=self.cfg["keyword_weight"], log=self.log)

    def _progress(self, frac: float, text: str) -> None:
        if self.progress_cb:
            try:
                self.progress_cb(max(0.0, min(1.0, frac)), text)
            except Exception:
                pass

    def run(self, use_ai: bool = True, reevaluate_old: Optional[bool] = None) -> Dict[str, Any]:
        t0 = time.time()
        cfg = self.cfg
        reevaluate_old = cfg.get("reevaluate_old", False) if reevaluate_old is None else reevaluate_old
        ensure_dirs()
        reports: Dict[str, str] = {}

        # 1. Сбор (0–40%)
        raw, source_stats = self.scraper.scrape_all(lambda f, t: self._progress(0.40 * f, t))
        jobs = dedup_jobs(raw)
        self.log(f"✅ Собрано {len(raw)}, уникальных {len(jobs)}")
        if jobs:
            try:
                reports["all"] = save_excel(jobs, "ALL_scraped_links", [
                    ("title", "Название вакансии"), ("company", "Компания"), ("salary", "Зарплата"),
                    ("source", "Источник"), ("url", "Ссылка")])
            except Exception as e:
                self.log(f"⚠️ Не сохранил ALL_scraped_links: {e}")

        # 2. История + новые
        self.db.upsert_jobs(jobs)
        new_count = sum(1 for j in jobs if j.get("is_new"))

        # 3. Скоринг по ключевым словам
        for j in jobs:
            j["keyword_score"] = keyword_score(j, self.keywords)
            j["uid"] = job_uid(j)
            if j.get("prev_ai_score") is not None:
                j.update({"ai_score": j["prev_ai_score"], "ai_reason": j.get("prev_ai_reason") or "",
                          "ai_missing": j.get("prev_ai_missing") or "", "ai_model": j.get("prev_ai_model"),
                          "ai_status": "cached"})

        # 4. Отбор кандидатов на AI
        min_kw = cfg["min_keyword_score_for_ai"]
        need_ai = [j for j in jobs if j["keyword_score"] >= min_kw and
                   (reevaluate_old or j.get("ai_status") != "cached")]
        need_ai.sort(key=lambda x: x["keyword_score"], reverse=True)
        candidates = need_ai[: cfg["ai_limit"]] if (use_ai and self.ai is not None) else []
        if candidates:
            try:
                reports["top_pre_ai"] = save_excel(candidates, f"backup_top{len(candidates)}_pre_ai")
            except Exception as e:
                self.log(f"⚠️ Не сохранил бэкап перед AI: {e}")

        # 5. Полные описания (40–55%)
        if candidates and cfg.get("fetch_full_descriptions", True):
            self._progress(0.40, "Догружаю полные описания вакансий…")
            n = self.scraper.fetch_descriptions(
                candidates, lambda i, tot: self._progress(0.40 + 0.15 * i / max(1, tot), f"Описания: {i}/{tot}"))
            self.log(f"📄 Догружено описаний: {n}")

        # 6. AI (55–95%)
        ai_ok = ai_failed = 0
        if candidates:
            self._progress(0.55, f"AI-оценка {len(candidates)} вакансий…")
            ai_ok, ai_failed = self.matcher.score_with_ai(
                candidates, lambda d, tot: self._progress(0.55 + 0.40 * d / max(1, tot), f"AI-оценка: {d}/{tot}"))
            self.log(f"🤖 AI: успешно {ai_ok}, с ошибкой {ai_failed}")

        # 7. Итог
        for j in jobs:
            ai = j.get("ai_score") if j.get("ai_status") in ("ok", "cached") else None
            j["combined_score"] = combine_scores(j["keyword_score"], ai, cfg["keyword_weight"])
            if j.get("ai_status") is None:
                j["ai_status"] = "not_scored"
        jobs.sort(key=lambda x: (x["combined_score"], x["keyword_score"]), reverse=True)
        self.db.save_scores(jobs)

        matched = [j for j in jobs if j["combined_score"] >= cfg["min_match_score"]]
        try:
            if jobs:
                reports["report"] = save_excel([j for j in jobs if j["combined_score"] >= 20] or jobs, "jobs_report")
        except Exception as e:
            self.log(f"⚠️ Не сохранил отчёт: {e}")
        self._progress(1.0, "Готово")

        ai_stats = self.ai.stats() if self.ai else {"provider": None, "error_count": 0, "calls_ok": 0}
        ai_stats.update({"scored_ok": ai_ok, "scored_failed": ai_failed, "candidates": len(candidates),
                         "cached": sum(1 for j in jobs if j.get("ai_status") == "cached"),
                         "batches_ok": self.matcher.ai_batches_ok, "batches_failed": self.matcher.ai_batches_failed,
                         "single_fallbacks": self.matcher.ai_single_fallbacks})
        result = {
            "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "duration_min": round((time.time() - t0) / 60, 1),
            "jobs": jobs, "matched_count": len(matched), "new_count": new_count,
            "raw_count": len(raw), "source_stats": source_stats, "ai_stats": ai_stats,
            "reports": {k: v for k, v in reports.items() if v},
        }
        save_last_run(result)
        return result

    # совместимость со старым интерфейсом
    def search_and_match(self) -> List[Dict[str, Any]]:
        return self.run()["jobs"]


def save_last_run(result: Dict[str, Any]) -> None:
    try:
        ensure_dirs()
        with open(LAST_RUN_PATH, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, default=str)
    except Exception:
        pass


def load_last_run() -> Optional[Dict[str, Any]]:
    try:
        with open(LAST_RUN_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and isinstance(data.get("jobs"), list) else None
    except Exception:
        return None
