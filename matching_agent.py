# matching_agent.py
"""
Оценка вакансий:
1) многоуровневый скоринг по ключевым словам (быстро, бесплатно, для всех вакансий);
2) пакетная AI-оценка (по 5–8 вакансий в запросе) с причиной оценки и списком недостающего;
   если пакет не разобрался — автоматически оцениваем вакансии по одной.
"""
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ai_client import AIClient, AIError

# ----------------------------------------------------------------- keyword scoring
# Никаких встроенных списков профессий: оценка строится ТОЛЬКО из ключевых слов,
# которые пользователь задаёт во вкладке «Источники и ключевые слова» (config.json),
# и (если своих слов нет) из навыков/должности его резюме (resume.json).


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").lower().replace("ё", "е"))


def _kw_pattern(keyword: str) -> Optional[re.Pattern]:
    """
    Ключевое слово → регулярное выражение по нормализованному тексту.
    * фраза из нескольких слов ищется целиком, между словами допускаются пробел/дефис;
    * длинные слова (>= 5 букв) допускают окончания (python → python, «разработчик» → «разработчика»);
    * короткие слова и слова с цифрами/символами (C++, Go, SQL) ищутся как отдельные слова.
    """
    kw = _norm(keyword).strip()
    if not kw:
        return None
    words = [w for w in re.split(r"\s+", kw) if w]
    parts = []
    for i, w in enumerate(words):
        esc = re.escape(w)
        last = i == len(words) - 1
        if last and len(w) >= 5 and re.fullmatch(r"[a-zа-я-]+", w) and not w.endswith(("ing", "er")):
            esc += r"\w*"
        parts.append(esc)
    body = r"[\s\-]+".join(parts)
    left = r"(?<!\w)" if re.match(r"\w", kw) else ""
    right = r"(?!\w)" if re.search(r"\w$", kw) or body.endswith(r"\w*") is False else ""
    try:
        return re.compile(left + body + right)
    except re.error:
        return re.compile(re.escape(kw))


def _hits(keywords: List[str], text: str) -> List[str]:
    found = []
    for kw in keywords or []:
        pat = _kw_pattern(kw)
        if pat is not None and pat.search(text):
            found.append(kw)
    return found


def keyword_score(job: Dict[str, Any], keywords: Optional[Dict[str, List[str]]] = None) -> float:
    """
    0–100. keywords = {"high": [...], "medium": [...], "exclude": [...]}.
    Заголовок весит больше описания. Стоп-слово в заголовке почти обнуляет оценку.
    Если ключевых слов нет совсем — нейтральные 50 для всех (дальше решает AI или пользователь).
    """
    keywords = keywords or {}
    high = list(keywords.get("high") or [])
    medium = list(keywords.get("medium") or [])
    exclude = list(keywords.get("exclude") or [])
    title = _norm(job.get("title"))
    desc = _norm(job.get("description"))[:6000]

    if not high and not medium:
        score = 50.0
    else:
        score = 0.0
        h_title, m_title = _hits(high, title), _hits(medium, title)
        h_desc, m_desc = _hits(high, desc), _hits(medium, desc)
        if h_title:
            score += 60 + min(15, 5 * (len(h_title) - 1))
        elif m_title:
            score += 35 + min(10, 5 * (len(m_title) - 1))
        if h_desc:
            score += min(25, 8 * len(h_desc) + (7 if not h_title else 0))
        if m_desc:
            score += min(12, 3 * len(m_desc))
        if not high and m_title:
            score += 15  # только средние слова заданы — совпадение в заголовке ценнее

    if exclude:
        if _hits(exclude, title):
            score = min(score, 5.0) - 5.0
        elif _hits(exclude, desc):
            score -= 20
    return float(max(0, min(100, round(score, 1))))


def build_keywords(cfg: Dict[str, Any], resume_keywords: Optional[List[str]] = None) -> Dict[str, List[str]]:
    """Ключевые слова из config.json; если high и medium пусты — навыки/роль из резюме как medium."""
    high = list(cfg.get("keywords_high") or [])
    medium = list(cfg.get("keywords_medium") or [])
    if not high and not medium and resume_keywords:
        medium = list(resume_keywords)
    return {"high": high, "medium": medium, "exclude": list(cfg.get("keywords_exclude") or [])}


def relevance_terms(cfg: Dict[str, Any], resume_keywords: Optional[List[str]] = None) -> List[str]:
    """Слова для грубого отбора постов/карточек без поиска: ключевые слова + поисковые запросы."""
    kw = build_keywords(cfg, resume_keywords)
    terms = kw["high"] + kw["medium"] + list(cfg.get("search_queries") or []) + list(cfg.get("other_queries") or [])
    out, seen = [], set()
    for t in terms:
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def matches_any(text: str, terms: List[str]) -> bool:
    if not terms:
        return True
    return bool(_hits(terms, _norm(text)))


def combine_scores(kw: float, ai: Optional[float], keyword_weight: float = 0.4) -> float:
    if ai is None:
        return round(float(kw), 1)
    return round(float(kw) * keyword_weight + float(ai) * (1 - keyword_weight), 1)


# ----------------------------------------------------------------- AI scoring
SYSTEM_PROMPT = (
    "Ты опытный HR-эксперт и карьерный консультант. "
    "Оцениваешь, насколько вакансии подходят кандидату по его резюме. Отвечаешь строго JSON без пояснений вокруг."
)


def _clip(text: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _to_score(value: Any) -> Optional[float]:
    try:
        if isinstance(value, str):
            m = re.search(r"-?\d+(?:[.,]\d+)?", value)
            value = m.group(0).replace(",", ".") if m else None
        if value is None:
            return None
        return float(max(0, min(100, float(value))))
    except Exception:
        return None


def _missing_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "; ".join(str(v).strip() for v in value if str(v).strip())
    return str(value).strip()


def parse_ai_results(data: Any) -> Dict[str, Dict[str, Any]]:
    """Приводит любой разумный JSON-ответ к {id: {score, reason, missing}}."""
    items: List[Any] = []
    if isinstance(data, dict):
        for key in ("results", "vacancies", "items", "data", "scores", "evaluations"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
        else:
            if "id" in data and ("score" in data or "match" in data):
                items = [data]
            else:  # формат {"1": {...}, "2": {...}}
                for k, v in data.items():
                    if not str(k).strip().isdigit():
                        continue
                    if isinstance(v, dict):
                        items.append({"id": k, **v})
                    elif _to_score(v) is not None:
                        items.append({"id": k, "score": v})
    elif isinstance(data, list):
        items = data
    out: Dict[str, Dict[str, Any]] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        jid = str(it.get("id", it.get("job_id", it.get("vacancy_id", "")))).strip()
        score = _to_score(it.get("score", it.get("match", it.get("rating"))))
        if not jid or score is None:
            continue
        out[jid] = {
            "score": score,
            "reason": str(it.get("reason") or it.get("explanation") or it.get("comment") or "").strip(),
            "missing": _missing_to_text(it.get("missing") or it.get("gaps")),
        }
    return out


class JobMatchingAgent:
    def __init__(self, ai_client: Optional[AIClient], resume_profile: str, batch_size: int = 6,
                 pause_seconds: float = 1.5, keyword_weight: float = 0.4,
                 log: Callable[[str], None] = print):
        self.ai = ai_client
        self.resume_profile = resume_profile
        self.batch_size = max(1, int(batch_size))
        self.pause = max(0.0, float(pause_seconds))
        self.keyword_weight = keyword_weight
        self.log = log or (lambda *_: None)
        self.ai_batches_ok = 0
        self.ai_batches_failed = 0
        self.ai_single_fallbacks = 0

    keyword_matching = staticmethod(keyword_score)  # совместимость со старым кодом

    def _build_prompt(self, jobs: List[Dict[str, Any]], ids: List[str]) -> str:
        blocks = []
        desc_limit = 1800 if len(jobs) > 1 else 3500
        for jid, job in zip(ids, jobs):
            blocks.append(
                f"### id: {jid}\n"
                f"Должность: {_clip(job.get('title'), 200)}\n"
                f"Компания: {_clip(job.get('company'), 120) or 'не указана'}\n"
                f"Зарплата: {_clip(job.get('salary'), 80) or 'не указана'}\n"
                f"Источник: {job.get('source', '')}\n"
                f"Описание: {_clip(job.get('description'), desc_limit) or 'нет описания — оценивай по названию и компании'}"
            )
        return f"""ПРОФИЛЬ КАНДИДАТА:
{self.resume_profile}

ВАКАНСИИ ({len(jobs)} шт.):
{chr(10).join(blocks)}

Оцени соответствие КАЖДОЙ вакансии кандидату по шкале 0–100:
- 85–100: роль, специализация и уровень точно совпадают с профилем кандидата;
- 60–84: близкая роль, частичное совпадение;
- 30–59: смежная роль или уровень заметно ниже/выше;
- 0–29: не подходит (другая профессия и т.п.).
Учитывай требуемые навыки, уровень кандидата, город/удалёнку и зарплатные ожидания, если они указаны.

Верни строго JSON-объект такого вида:
{{"results": [{{"id": "<id вакансии>", "score": <целое 0-100>, "reason": "<1–2 предложения по-русски, почему такая оценка>", "missing": "<чего не хватает кандидату или пустая строка>"}}]}}
В массиве results должно быть ровно {len(jobs)} элементов — по одному на каждый id."""

    def _score_group(self, jobs: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
        ids = [str(i + 1) for i in range(len(jobs))]
        data = self.ai.chat_json(SYSTEM_PROMPT, self._build_prompt(jobs, ids))
        parsed = parse_ai_results(data)
        result = {int(k) - 1: v for k, v in parsed.items() if k.isdigit() and 0 < int(k) <= len(jobs)}
        if len(jobs) == 1 and not result:
            # одиночный ответ без id: {"score": 77, "reason": "..."} или [{"score": 77}]
            obj = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else data
            if isinstance(obj, dict):
                if isinstance(obj.get("results"), list) and obj["results"] and isinstance(obj["results"][0], dict):
                    obj = obj["results"][0]
                score = _to_score(obj.get("score", obj.get("match")))
                if score is not None:
                    result = {0: {"score": score, "reason": str(obj.get("reason") or ""),
                                  "missing": _missing_to_text(obj.get("missing"))}}
        return result

    def _apply(self, job: Dict[str, Any], res: Dict[str, Any]) -> None:
        job["ai_score"] = res["score"]
        job["ai_reason"] = res.get("reason") or ""
        job["ai_missing"] = res.get("missing") or ""
        job["ai_status"] = "ok"
        job["ai_model"] = self.ai.last_model_used if self.ai else None

    def score_with_ai(self, jobs: List[Dict[str, Any]],
                      progress: Optional[Callable[[int, int], None]] = None) -> Tuple[int, int]:
        """Оценивает jobs пакетами. Возвращает (успешно, с ошибкой)."""
        if not jobs:
            return 0, 0
        if self.ai is None:
            for job in jobs:
                job["ai_status"] = "skipped"
            return 0, 0
        done = ok = failed = 0
        total = len(jobs)
        fatal: Optional[str] = None
        for start in range(0, total, self.batch_size):
            batch = jobs[start:start + self.batch_size]
            if fatal:
                for job in batch:
                    job.update({"ai_status": "error", "ai_reason": f"⚠️ AI не выполнен: {fatal}"})
                    failed += 1
                continue
            results: Dict[int, Dict[str, Any]] = {}
            try:
                results = self._score_group(batch)
                if results:
                    self.ai_batches_ok += 1
                else:
                    self.ai_batches_failed += 1
                    self.log("⚠️ Пакет не разобран — оцениваю вакансии по одной")
            except AIError as e:
                self.ai_batches_failed += 1
                msg = str(e)
                if "Нет API-ключа" in msg or "Ключ отклонён" in msg:
                    fatal = msg
                self.log(f"⚠️ Ошибка AI для пакета: {msg[:200]}")
            except Exception as e:  # на всякий случай: никаких тихих нулей
                self.ai_batches_failed += 1
                self.ai._record_error(f"Неожиданная ошибка пакета: {e}")
                self.log(f"⚠️ Неожиданная ошибка пакета: {e}")

            for i, job in enumerate(batch):
                if i in results:
                    self._apply(job, results[i])
                    ok += 1
                    continue
                if fatal:
                    job.update({"ai_status": "error", "ai_reason": f"⚠️ AI не выполнен: {fatal}"})
                    failed += 1
                    continue
                # запасной путь: по одной вакансии
                self.ai_single_fallbacks += 1
                try:
                    single = self._score_group([job])
                    if 0 in single:
                        self._apply(job, single[0])
                        ok += 1
                    else:
                        raise AIError("модель не вернула оценку")
                except Exception as e:
                    job.update({"ai_status": "error", "ai_reason": f"⚠️ Ошибка AI: {str(e)[:200]}"})
                    failed += 1
                    if "Нет API-ключа" in str(e) or "Ключ отклонён" in str(e):
                        fatal = str(e)
                if self.pause:
                    time.sleep(min(self.pause, 1.0))
            done += len(batch)
            if progress:
                progress(done, total)
            if self.pause and start + self.batch_size < total:
                time.sleep(self.pause)
        return ok, failed
