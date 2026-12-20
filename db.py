# db.py
"""
История вакансий в SQLite (jobs_history.db) + умная дедупликация.

* url_norm — нормализованная ссылка (без utm/from/hhtmFrom, без хвостового «/», hh.ru/vacancy/<id>, t.me/<канал>/<id>).
* dedup_key — «название|компания» после нормализации; для заглушек вроде
  «Работодатель на Avito» ключ не строится, чтобы разные вакансии не склеивались.
"""
import hashlib
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

from config_manager import DB_PATH

STATUSES = ["new", "viewed", "applied", "rejected"]
STATUS_LABELS = {"new": "🆕 Новая", "viewed": "👀 Просмотрена", "applied": "📨 Отклик", "rejected": "🚫 Не подходит"}

PLACEHOLDER_COMPANIES = {
    "", "работодатель на avito", "из агрегатора jobcareer",
    "локальная доска мск", "не указана", "компания не указана", "конфиденциально",
    "работодатель", "прямой работодатель", "nan", "none",
}

TRACKING_PARAMS = {
    "from", "hhtmfrom", "hhtmfromlabel", "query", "ref", "referer", "referrer", "source", "src",
    "yclid", "gclid", "fbclid", "_openstat", "context", "position", "searchid", "search_id",
    "requestid", "request_id", "vss", "t", "utm", "frm", "hhtmsource",
}

_LEGAL_RE = re.compile(r"\b(ооо|оао|зао|пао|ао|ип|нко|ано|фгуп|гбу|llc|ltd|inc|gmbh|corp|co)\b\.?", re.I)


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def normalize_text(value: Any) -> str:
    text = str(value or "").lower().replace("ё", "е")
    text = _LEGAL_RE.sub(" ", text)
    text = re.sub(r"[\"'«»“”„`’]", "", text)
    text = re.sub(r"[^\w\s+#-]", " ", text)
    text = re.sub(r"[\s_-]+", " ", text)
    return text.strip()


def is_placeholder_company(company: Any) -> bool:
    norm = normalize_text(company)
    return norm in PLACEHOLDER_COMPANIES or norm.startswith("tg ") or norm.startswith("telegram ")


def normalize_url(url: Any) -> str:
    url = str(url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    if not re.match(r"^[a-z]+://", url, re.I):
        url = "https://" + url.lstrip("/")
    try:
        parts = urlsplit(url)
    except ValueError:
        return url.lower()
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = re.sub(r"/{2,}", "/", parts.path or "")
    # hh.ru (включая spb.hh.ru, hh.kz, …): только номер вакансии
    if re.search(r"(^|\.)hh\.(ru|kz|uz|by)$", host) or host.endswith("headhunter.ru"):
        m = re.search(r"/vacancy/(\d+)", path)
        if m:
            return f"hh.ru/vacancy/{m.group(1)}"
    # Telegram: t.me/s/channel/123 → t.me/channel/123
    if host in ("t.me", "telegram.me"):
        m = re.match(r"^/(?:s/)?([A-Za-z0-9_]+)/(\d+)", path)
        if m:
            return f"t.me/{m.group(1).lower()}/{m.group(2)}"
    path = path.rstrip("/")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS]
    query.sort()
    result = f"{host}{path}"
    if query:
        result += "?" + urlencode(query)
    return result


def make_dedup_key(title: Any, company: Any) -> Optional[str]:
    t = normalize_text(title)
    if not t or is_placeholder_company(company):
        return None
    return f"{t}|{normalize_text(company)}"


def job_uid(job: Dict[str, Any]) -> str:
    """Стабильный идентификатор вакансии для ключей интерфейса."""
    base = job.get("url_norm") or normalize_url(job.get("url")) or f"{job.get('title')}|{job.get('company')}"
    return hashlib.md5(base.encode("utf-8")).hexdigest()[:12]


def _richness(job: Dict[str, Any]) -> int:
    return len(str(job.get("description") or "")) + (50 if job.get("salary") else 0) + \
        (30 if not is_placeholder_company(job.get("company")) else 0)


def dedup_jobs(jobs: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Убирает дубли внутри одного запуска (по ссылке и по «название+компания»)."""
    result: List[Dict[str, Any]] = []
    by_url: Dict[str, int] = {}
    by_key: Dict[str, int] = {}
    for job in jobs:
        if not job or not str(job.get("title") or "").strip():
            continue
        job = dict(job)
        job["title"] = re.sub(r"\s+", " ", str(job.get("title") or "")).strip()
        job["company"] = re.sub(r"\s+", " ", str(job.get("company") or "")).strip()
        job["url_norm"] = normalize_url(job.get("url"))
        key = make_dedup_key(job["title"], job["company"])
        job["dedup_key"] = key
        idx = by_url.get(job["url_norm"]) if job["url_norm"] else None
        if idx is None and key:
            idx = by_key.get(key)
        if idx is None:
            result.append(job)
            idx = len(result) - 1
        else:
            kept = result[idx]
            also = set(kept.get("also_on") or [])
            if job.get("source") and job.get("source") != kept.get("source"):
                also.add(job["source"])
            if _richness(job) > _richness(kept):
                job["also_on"] = sorted(also | ({kept.get("source")} if kept.get("source") else set()) - {job.get("source")})
                result[idx] = job
            else:
                for field in ("description", "salary"):
                    if not kept.get(field) and job.get(field):
                        kept[field] = job[field]
                kept["also_on"] = sorted(also)
        if result[idx]["url_norm"]:
            by_url[result[idx]["url_norm"]] = idx
        if job["url_norm"]:
            by_url[job["url_norm"]] = idx
        if key:
            by_key[key] = idx
    return result


class JobDB:
    COLUMNS = {
        "url_norm": "TEXT NOT NULL UNIQUE",
        "url": "TEXT",
        "title": "TEXT",
        "company": "TEXT",
        "source": "TEXT",
        "salary": "TEXT",
        "description": "TEXT",
        "dedup_key": "TEXT",
        "keyword_score": "REAL",
        "ai_score": "REAL",
        "combined_score": "REAL",
        "ai_reason": "TEXT",
        "ai_missing": "TEXT",
        "ai_model": "TEXT",
        "ai_scored_at": "TEXT",
        "status": "TEXT DEFAULT 'new'",
        "first_seen": "TEXT",
        "last_seen": "TEXT",
        "applied_at": "TEXT",
        "notified_at": "TEXT",
        "cover_letter": "TEXT",
    }

    def __init__(self, path: str = DB_PATH):
        self.path = path
        self._init()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init(self) -> None:
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        with self._conn() as c:
            cols = ", ".join(f"{k} {v}" for k, v in self.COLUMNS.items())
            c.execute(f"CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, {cols})")
            existing = {r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
            for k, v in self.COLUMNS.items():  # миграция старых баз
                if k not in existing:
                    c.execute(f"ALTER TABLE jobs ADD COLUMN {k} {v.replace('NOT NULL UNIQUE', '')}")
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_dedup ON jobs(dedup_key)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)")

    # -------------------------------------------------------------- write
    def upsert_jobs(self, jobs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Сохраняет вакансии. Каждой проставляет: db_id, is_new, status, а также
        прошлую AI-оценку (ai_score/ai_reason/…), если она уже была.
        """
        ts = now_str()
        with self._conn() as c:
            for job in jobs:
                url_norm = job.get("url_norm") or normalize_url(job.get("url"))
                key = job.get("dedup_key", make_dedup_key(job.get("title"), job.get("company")))
                if not url_norm:
                    url_norm = "nourl:" + (key or normalize_text(job.get("title")))
                job["url_norm"] = url_norm
                row = c.execute("SELECT * FROM jobs WHERE url_norm = ?", (url_norm,)).fetchone()
                if row is None and key:
                    row = c.execute("SELECT * FROM jobs WHERE dedup_key = ? ORDER BY id LIMIT 1", (key,)).fetchone()
                if row is None:
                    cur = c.execute(
                        "INSERT INTO jobs (url_norm, url, title, company, source, salary, description, dedup_key, "
                        "status, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (url_norm, job.get("url"), job.get("title"), job.get("company"), job.get("source"),
                         job.get("salary"), job.get("description"), key, "new", ts, ts))
                    job.update({"db_id": cur.lastrowid, "is_new": True, "status": "new", "first_seen": ts})
                else:
                    desc = job.get("description") or row["description"]
                    if row["description"] and len(row["description"] or "") > len(job.get("description") or ""):
                        desc = row["description"]
                    c.execute("UPDATE jobs SET last_seen=?, description=?, salary=COALESCE(NULLIF(?, ''), salary), "
                              "url=COALESCE(NULLIF(url, ''), ?) WHERE id=?",
                              (ts, desc, job.get("salary") or "", job.get("url"), row["id"]))
                    job.update({
                        "db_id": row["id"], "is_new": False, "status": row["status"] or "new",
                        "first_seen": row["first_seen"], "description": desc,
                        "prev_ai_score": row["ai_score"], "prev_ai_reason": row["ai_reason"],
                        "prev_ai_missing": row["ai_missing"], "prev_ai_model": row["ai_model"],
                    })
                    job["url_norm"] = row["url_norm"]
        return jobs

    def save_scores(self, jobs: List[Dict[str, Any]]) -> None:
        with self._conn() as c:
            for job in jobs:
                if not job.get("db_id"):
                    continue
                fresh_ai = job.get("ai_status") == "ok"
                c.execute(
                    "UPDATE jobs SET keyword_score=?, combined_score=?, description=COALESCE(NULLIF(?, ''), description)"
                    + (", ai_score=?, ai_reason=?, ai_missing=?, ai_model=?, ai_scored_at=?" if fresh_ai else "")
                    + " WHERE id=?",
                    (job.get("keyword_score"), job.get("combined_score"), job.get("description") or "")
                    + ((job.get("ai_score"), job.get("ai_reason"), job.get("ai_missing"), job.get("ai_model"),
                        now_str()) if fresh_ai else ())
                    + (job["db_id"],))

    def set_status(self, url_norm: str, status: str) -> bool:
        if status not in STATUSES:
            raise ValueError(f"Неизвестный статус: {status}")
        with self._conn() as c:
            if status == "applied":
                cur = c.execute("UPDATE jobs SET status=?, applied_at=COALESCE(applied_at, ?) WHERE url_norm=?",
                                (status, now_str(), url_norm))
            else:
                cur = c.execute("UPDATE jobs SET status=? WHERE url_norm=?", (status, url_norm))
            return cur.rowcount > 0

    def save_cover_letter(self, url_norm: str, text: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE jobs SET cover_letter=? WHERE url_norm=?", (text, url_norm))

    def mark_notified(self, url_norms: List[str]) -> None:
        ts = now_str()
        with self._conn() as c:
            c.executemany("UPDATE jobs SET notified_at=? WHERE url_norm=?", [(ts, u) for u in url_norms])

    # -------------------------------------------------------------- read
    def get_job(self, url_norm: str) -> Optional[Dict[str, Any]]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM jobs WHERE url_norm=?", (url_norm,)).fetchone()
            return dict(row) if row else None

    def is_notified(self, url_norm: str) -> bool:
        job = self.get_job(url_norm)
        return bool(job and job.get("notified_at"))

    def get_history(self, status: Optional[str] = None, min_score: float = 0, limit: int = 1000,
                    search: str = "") -> List[Dict[str, Any]]:
        sql = "SELECT * FROM jobs WHERE COALESCE(combined_score, keyword_score, 0) >= ?"
        args: List[Any] = [min_score]
        if status and status in STATUSES:
            sql += " AND status = ?"
            args.append(status)
        if search:
            sql += " AND (LOWER(title) LIKE ? OR LOWER(company) LIKE ?)"
            args += [f"%{search.lower()}%"] * 2
        sql += " ORDER BY last_seen DESC, combined_score DESC LIMIT ?"
        args.append(int(limit))
        with self._conn() as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    def stats(self) -> Dict[str, int]:
        with self._conn() as c:
            total = c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            by_status = {r[0] or "new": r[1] for r in c.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status")}
            scored = c.execute("SELECT COUNT(*) FROM jobs WHERE ai_score IS NOT NULL").fetchone()[0]
        return {"total": total, "ai_scored": scored, **{s: by_status.get(s, 0) for s in STATUSES}}
