# job_scraper.py
"""
Сбор вакансий из всех источников. Поисковые запросы берутся из config.json (search_queries).

SSL-проверка для сайтов отключена намеренно (verify=False) — оставлено для совместимости с частью сайтов,
предупреждения InsecureRequestWarning подавлены.
"""
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, quote_plus

import requests
import urllib3
from bs4 import BeautifulSoup
from urllib3.exceptions import InsecureRequestWarning

from hh_utils import (clean_hh_url, clean_text, hh_vacancy_id, html_to_text, is_captcha_page,
                      parse_hh_serp_html, parse_hh_vacancy_html)

urllib3.disable_warnings(InsecureRequestWarning)

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")
HH_API_UA = "JobAgent/2.0 (job-search-bot)"

# Отбор «релевантных» постов/карточек идёт ТОЛЬКО по ключевым словам и запросам пользователя
# (см. matching_agent.relevance_terms). Если пользователь ничего не задал — фильтр пропускает всё.


_NOT_COMPANY_RE = (r"^(росси|москв|петербург|санкт|спб|команд|офис|отдел|штат|проект|агентств[оа]?$|"
                   r"\w+ск(ой|ом|ая|ую|ий)\b|\w+ской|регион|город|област|край|удал[её]н)")


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


class JobScraper:
    def __init__(self, config: Optional[Dict[str, Any]] = None, log: Callable[[str], None] = print):
        from config_manager import load_config
        self.cfg = load_config() if config is None else dict(config)
        self.log = log or (lambda *_: None)
        self.queries: List[str] = list(self.cfg.get("search_queries") or [])
        self.other_queries: List[str] = list(self.cfg.get("other_queries") or self.queries)
        self.relevance: List[str] = list(self.cfg.get("relevance_terms") or [])
        self.max_q = int(self.cfg.get("max_queries_per_source", 6))
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.6,en;q=0.4",
            "Connection": "keep-alive",
        })
        self.source_notes: Dict[str, str] = {}
        self.last_block: Optional[str] = None

    # ------------------------------------------------------------------ http
    def _make_request(self, url: str, params: Optional[dict] = None, max_retries: int = 2,
                      timeout: int = 15, headers: Optional[dict] = None) -> Optional[requests.Response]:
        for attempt in range(max_retries):
            try:
                r = self.session.get(url, params=params, timeout=timeout, verify=False,
                                     allow_redirects=True, headers=headers)
                head = r.text[:4000].lower() if r.text else ""
                if r.status_code in (403, 429) or "<title>captcha" in head or "доступ ограничен" in head:
                    self.last_block = f"сайт блокирует запросы (HTTP {r.status_code}{', капча' if 'captcha' in head else ''})"
                return r
            except requests.exceptions.RequestException as e:
                self.log(f"⚠️ {url[:70]}: {type(e).__name__}, попытка {attempt + 1}/{max_retries}")
                time.sleep(1.5 * (attempt + 1))
        return None

    def _queries(self, limit: Optional[int] = None) -> List[str]:
        """Запросы для остальных сайтов (other_queries, иначе запросы HH)."""
        return self.other_queries[: (limit or self.max_q)]

    def _relevant(self, text: str) -> bool:
        from matching_agent import matches_any
        return matches_any(text, self.relevance)

    def _remote_suffix(self) -> str:
        return "&schedule=remote" if self.cfg.get("hh_remote_only") else ""

    # ================================================================== HH.ru
    def scrape_hh_ru(self, queries: Optional[List[str]] = None) -> List[Dict]:
        """HH: официальный API (если в .env есть HH_ACCESS_TOKEN) → HTML-выдача → Playwright (запасной)."""
        queries = queries or self.queries
        if not queries:
            self.source_notes["HH.ru"] = "нет поисковых запросов — добавьте их во вкладке «Источники»"
            return []
        area = int(self.cfg.get("region", {}).get("hh_area", 1))
        pages = int(self.cfg.get("hh_pages", 2))
        token = (os.getenv("HH_ACCESS_TOKEN") or "").strip()
        if token:
            jobs = self._hh_api_search(queries, area, pages, token)
            if jobs:
                self.source_notes["HH.ru"] = "официальный API (токен)"
                return jobs
            self.log("⚠️ HH API с токеном ничего не вернул — перехожу на HTML-выдачу")

        jobs, captcha = self._hh_html_search(queries, area, pages)
        if jobs:
            self.source_notes["HH.ru"] = "HTML-выдача hh.ru"
            return jobs
        if self.cfg.get("hh_use_playwright_fallback", True):
            self.log("🌐 HH: HTML-выдача пуста" + (" (капча)" if captcha else "") + " — пробую через браузер Playwright")
            try:
                from hh_parser_sync import search_hh_vacancies
                jobs = search_hh_vacancies(queries[:5], area=area, pages=pages, remote=bool(self.cfg.get("hh_remote_only")))
                self.source_notes["HH.ru"] = "Playwright (браузер)"
                return jobs
            except Exception as e:
                self.log(f"⚠️ HH Playwright: {str(e)[:200]}")
        return []

    def _hh_api_search(self, queries: List[str], area: int, pages: int, token: str) -> List[Dict]:
        headers = {"User-Agent": HH_API_UA, "HH-User-Agent": HH_API_UA, "Authorization": f"Bearer {token}"}
        jobs = []
        for q in queries:
            for page in range(pages):
                try:
                    r = requests.get("https://api.hh.ru/vacancies", headers=headers, timeout=20,
                                     params={"text": q, "area": area, "per_page": 50, "page": page,
                                             "order_by": "publication_time",
                                             **({"schedule": "remote"} if self.cfg.get("hh_remote_only") else {})})
                except requests.RequestException as e:
                    self.log(f"⚠️ HH API: {e}")
                    break
                if r.status_code != 200:
                    self.log(f"⚠️ HH API {r.status_code}: {r.text[:150]}")
                    return jobs
                data = r.json()
                for it in data.get("items", []):
                    sal = it.get("salary") or {}
                    salary = ""
                    if sal:
                        salary = " – ".join(str(x) for x in (sal.get("from"), sal.get("to")) if x)
                        salary = f"{salary} {sal.get('currency') or ''}".strip()
                    snip = it.get("snippet") or {}
                    desc = " ".join(html_to_text(snip.get(k) or "") for k in ("requirement", "responsibility"))
                    jobs.append({
                        "title": it.get("name", ""),
                        "company": (it.get("employer") or {}).get("name", ""),
                        "url": clean_hh_url(it.get("alternate_url", "")),
                        "salary": salary,
                        "description": desc.strip(),
                        "skills": [],
                        "source": "HH.ru",
                    })
                if page + 1 >= int(data.get("pages", 1)):
                    break
                time.sleep(0.4)
        return jobs

    def _hh_html_search(self, queries: List[str], area: int, pages: int) -> Tuple[List[Dict], bool]:
        jobs, captcha = [], False
        for q in queries:
            for page in range(pages):
                url = (f"https://hh.ru/search/vacancy?text={quote_plus(q)}&area={area}&page={page}"
                       f"&items_on_page=50&order_by=publication_time&search_period=30" + self._remote_suffix())
                r = self._make_request(url)
                if r is None or r.status_code != 200:
                    self.log(f"⚠️ HH: «{q}» стр.{page}: HTTP {getattr(r, 'status_code', 'нет ответа')}")
                    break
                if is_captcha_page(r.text):
                    captcha = True
                    self.log("⚠️ HH попросил капчу")
                    return jobs, captcha
                found = parse_hh_serp_html(r.text)
                jobs.extend(found)
                if len(found) < 20:
                    break
                time.sleep(1.0)
            time.sleep(0.8)
        return jobs, captcha

    def fetch_hh_details(self, job: Dict) -> bool:
        vid = hh_vacancy_id(job.get("url", ""))
        if not vid:
            return False
        token = (os.getenv("HH_ACCESS_TOKEN") or "").strip()
        if token:
            try:
                r = requests.get(f"https://api.hh.ru/vacancies/{vid}", timeout=20, headers={
                    "User-Agent": HH_API_UA, "HH-User-Agent": HH_API_UA, "Authorization": f"Bearer {token}"})
                if r.status_code == 200:
                    data = r.json()
                    desc = html_to_text(data.get("description", ""))
                    skills = [s.get("name") for s in data.get("key_skills") or [] if s.get("name")]
                    if skills:
                        desc += "\nКлючевые навыки: " + ", ".join(skills)
                    if desc:
                        job["description"] = desc
                        return True
            except requests.RequestException:
                pass
        r = self._make_request(f"https://hh.ru/vacancy/{vid}")
        if r is None or r.status_code != 200 or is_captcha_page(r.text):
            return False
        info = parse_hh_vacancy_html(r.text)
        if info.get("description"):
            job["description"] = info["description"]
            if not job.get("salary") and info.get("salary"):
                job["salary"] = info["salary"]
            return True
        return False

    # ================================================================== Telegram
    @staticmethod
    def channel_username(value: str) -> Optional[str]:
        value = (value or "").strip()
        m = re.search(r"(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z0-9_]{4,})", value)
        if m:
            return m.group(1)
        m = re.match(r"^@?([A-Za-z0-9_]{4,})$", value)
        return m.group(1) if m else None

    @staticmethod
    def _message_text(el) -> str:
        for br in el.find_all("br"):
            br.replace_with("\n")
        text = el.get_text("")
        text = text.replace("\xa0", " ").replace("\u200b", "")
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
        return "\n".join(ln for ln in lines if ln)

    _EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]+")

    @classmethod
    def parse_tg_post(cls, text: str, username: str) -> Dict[str, str]:
        lines = [ln for ln in text.split("\n") if ln.strip()]
        title, company, salary = "", "", ""
        for ln in lines:
            cand = cls._EMOJI_RE.sub("", ln)
            cand = re.sub(r"#\S+", "", cand)
            cand = re.sub(r"^(вакансия|vacancy|ищем|требуется|позиция|position)\s*[:\-—]\s*", "", cand.strip(" •*-—|:"), flags=re.I)
            cand = cand.strip(" •*-—|:.")
            if len(cand) >= 4:
                title = cand
                break
        if not title:
            title = (lines[0] if lines else "Пост без текста")
        for ln in lines[:12]:
            m = re.match(r"^\W*(компания|company|работодатель|employer)\s*[:\-—]\s*(.+)$", ln, re.I)
            if m:
                company = m.group(2).strip()
                break
        if not company:
            # «Агентство X ищет специалиста» → компания X
            m = re.match(r"^(.{2,70}?)\s+ищ(?:е|у)т\s+(.{3,})$", title, re.I)
            if m:
                company, rest = m.group(1).strip(" «»\""), m.group(2).strip()
                title = rest[:1].upper() + rest[1:]
        if not company:
            # «Бренд-менеджер в Capital Group» → компания Capital Group
            m = re.match(r"^(.{3,90}?)\s+в\s+(?:компани[юи]\s+)?([«\"A-ZА-ЯЁ0-9].{1,150})$", title)
            if m:
                cand_company = re.sub(r"\s*\(.*$", "", m.group(2)).strip(" «»\",.")
                if cand_company and not re.match(_NOT_COMPANY_RE, cand_company, re.I):
                    title, company = m.group(1).strip(), cand_company[:80]
        for ln in lines[:15]:
            if re.search(r"з/?п|зарплат|оклад|доход|salary|₽|руб|\$|€|сум|usd", ln, re.I) and re.search(r"\d|обсужда|договор", ln, re.I):
                m = re.search(r"(з/?п|зарплат\w*|оклад|доход|salary)\s*[:\-—]?\s*(.+)", ln, re.I)
                salary = (m.group(2) if m else ln).strip()[:120]
                break
        return {"title": title[:160], "company": company[:100] or f"TG @{username}", "salary": salary}

    def scrape_telegram_channels(self, channels: Optional[List[str]] = None, days: Optional[int] = None,
                                 max_pages: Optional[int] = None, filter_keywords: Optional[bool] = None,
                                 stats: Optional[Dict[str, Any]] = None) -> List[Dict]:
        channels = channels if channels is not None else self.cfg.get("telegram_channels", [])
        days = int(days if days is not None else self.cfg.get("telegram_days", 30))
        max_pages = int(max_pages if max_pages is not None else self.cfg.get("telegram_pages_per_channel", 3))
        filter_keywords = self.cfg.get("telegram_filter_keywords", True) if filter_keywords is None else filter_keywords
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        jobs: List[Dict] = []
        for raw in channels:
            username = self.channel_username(raw)
            ch_stat = {"posts": 0, "kept": 0, "error": None}
            if not username:
                ch_stat["error"] = f"не понял адрес канала: {raw}"
                if stats is not None:
                    stats[str(raw)] = ch_stat
                continue
            url = f"https://t.me/s/{username}"
            for _ in range(max_pages):
                r = self._make_request(url)
                if r is None or r.status_code != 200:
                    ch_stat["error"] = f"HTTP {getattr(r, 'status_code', 'нет ответа')}"
                    break
                soup = BeautifulSoup(r.text, "html.parser")
                msgs = soup.select("div.tgme_widget_message[data-post]")
                if not msgs:
                    if ch_stat["posts"] == 0:
                        ch_stat["error"] = "канал не отдаёт веб-превью (закрыт/нет постов)"
                    break
                oldest_dt, min_id = None, None
                for m in msgs:
                    post = m.get("data-post", "")
                    try:
                        post_id = int(post.split("/")[-1])
                    except ValueError:
                        continue
                    min_id = post_id if min_id is None else min(min_id, post_id)
                    time_el = m.select_one(".tgme_widget_message_date time[datetime]") or m.select_one("time[datetime]")
                    dt = None
                    if time_el:
                        try:
                            dt = datetime.fromisoformat(time_el["datetime"].replace("Z", "+00:00"))
                        except ValueError:
                            dt = None
                    if dt and (oldest_dt is None or dt < oldest_dt):
                        oldest_dt = dt
                    ch_stat["posts"] += 1
                    text_el = m.select_one(".tgme_widget_message_text")
                    if not text_el or (dt and dt < cutoff):
                        continue
                    text = self._message_text(text_el)
                    if len(text) < 30:
                        continue
                    if filter_keywords and not self._relevant(text):
                        continue
                    parsed = self.parse_tg_post(text, username)
                    jobs.append({
                        "title": parsed["title"],
                        "company": parsed["company"],
                        "url": f"https://t.me/{post}",
                        "salary": parsed["salary"],
                        "description": text[:5000],
                        "skills": [],
                        "source": f"Telegram @{username}",
                        "published": dt.astimezone().strftime("%Y-%m-%d %H:%M") if dt else "",
                    })
                    ch_stat["kept"] += 1
                if oldest_dt and oldest_dt < cutoff:
                    break
                if not min_id or min_id <= 1:
                    break
                url = f"https://t.me/s/{username}?before={min_id}"
                time.sleep(0.7)
            if stats is not None:
                stats[username] = ch_stat
        return jobs

    # ================================================================== прочие сайты
    def scrape_habr_career(self, queries: Optional[List[str]] = None) -> List[Dict]:
        jobs = []
        for term in (queries or self._queries()):
            r = self._make_request(f"https://career.habr.com/vacancies?q={quote_plus(term)}&type=all")
            if r is None or r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for vac in soup.find_all("div", class_="vacancy-card"):
                title_el = vac.find("a", class_="vacancy-card__title-link")
                if not title_el:
                    continue
                company_el = vac.find(class_="vacancy-card__company-title")
                salary_el = vac.find(class_="vacancy-card__salary")
                skills_el = vac.find(class_="vacancy-card__skills")
                href = title_el.get("href", "")
                if not self._relevant(title_el.get_text(" ")):
                    continue  # Habr ищет широко (IT) — оставляем только «наши» роли
                jobs.append({
                    "title": clean_text(title_el.get_text(" ")),
                    "company": clean_text(company_el.get_text(" ")) if company_el else "",
                    "url": f"https://career.habr.com{href}" if href.startswith("/") else href,
                    "salary": clean_text(salary_el.get_text(" ")) if salary_el else "",
                    "description": clean_text(skills_el.get_text(" ")) if skills_el else "",
                    "skills": [], "source": "Habr Career",
                })
            time.sleep(0.5)
        return jobs

    def scrape_superjob(self, queries: Optional[List[str]] = None) -> List[Dict]:
        jobs = []
        for term in (queries or self._queries()):
            r = self._make_request(f"https://russia.superjob.ru/vacancy/search/?keywords={quote_plus(term)}&geo%5Bt%5D%5B0%5D=4")
            if r is None or r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            items = soup.find_all("div", class_=re.compile(r"vacancy-item|f-test-vacancy-item|f-test-search-result-item"))
            for item in items[:40]:
                link = item.find("a", href=re.compile(r"/vakansii/"))
                if not link:
                    continue
                title = clean_text(link.get_text(" "))
                if not title or not self._relevant(title):
                    continue
                company = item.find(class_=re.compile(r"f-test-text-vacancy-item-company-name|company"))
                salary = item.find(class_=re.compile(r"f-test-text-company-item-salary|salary"))
                href = link.get("href", "")
                jobs.append({
                    "title": title,
                    "company": clean_text(company.get_text(" ")) if company else "",
                    "url": f"https://russia.superjob.ru{href}" if href.startswith("/") else href,
                    "salary": clean_text(salary.get_text(" ")) if salary else "",
                    "description": "", "skills": [], "source": "SuperJob",
                })
            time.sleep(1)
        return jobs

    def scrape_avito(self, queries: Optional[List[str]] = None) -> List[Dict]:
        jobs = []
        for term in (queries or self._queries(3)):
            r = self._make_request(f"https://www.avito.ru/moskva/vakansii?q={quote_plus(term)}")
            if r is None or r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for item in soup.find_all("a", {"data-marker": "item-title"})[:30]:
                title = clean_text(item.get_text(" ") or item.get("title", ""))
                href = item.get("href", "")
                if title and self._relevant(title):
                    jobs.append({
                        "title": title, "company": "Работодатель на Avito",
                        "url": f"https://www.avito.ru{href}" if href.startswith("/") else href,
                        "salary": "", "description": "", "skills": [], "source": "Avito",
                    })
            time.sleep(1)
        return jobs

    def scrape_trudvsem(self, queries: Optional[List[str]] = None) -> List[Dict]:
        """Работа России — открытый API opendata.trudvsem.ru (Москва: регион 7700000000000)."""
        jobs = []
        for term in (queries or self._queries(3)):  # API медленный — максимум 3 запроса
            r = self._make_request("https://opendata.trudvsem.ru/api/v1/vacancies/region/7700000000000",
                                   params={"text": term, "limit": 50, "offset": 0},
                                   headers={"Accept": "application/json"}, max_retries=1, timeout=25)
            if r is None or r.status_code != 200:
                continue
            try:
                data = r.json()
            except ValueError:
                continue
            for wrapper in (data.get("results") or {}).get("vacancies") or []:
                v = wrapper.get("vacancy") or {}
                title = v.get("job-name") or ""
                if not title or not self._relevant(title):
                    continue
                smin, smax = v.get("salary_min"), v.get("salary_max")
                salary = (f"{smin} – {smax} ₽" if smin and smax else f"от {smin} ₽" if smin else
                          (v.get("salary") or ""))
                duties = html_to_text(str(v.get("duties") or ""))
                req = v.get("requirement") or {}
                if isinstance(req, dict) and req.get("qualification"):
                    duties += "\nТребования: " + html_to_text(str(req.get("qualification")))
                jobs.append({
                    "title": title,
                    "company": (v.get("company") or {}).get("name", ""),
                    "url": v.get("vac_url") or (f"https://trudvsem.ru/vacancy/card/{v.get('id')}" if v.get("id") else ""),
                    "salary": str(salary),
                    "description": duties[:3000],
                    "skills": [], "source": "TrudVsem.ru",
                })
            time.sleep(0.8)
        return jobs

    def scrape_rabota(self, queries: Optional[List[str]] = None) -> List[Dict]:
        jobs = []
        for term in (queries or self._queries()):
            r = None
            for url in (f"https://www.rabota.ru/vacancy/?query={quote_plus(term)}&location.regionId=3",
                        f"https://rabota.ru/vacancy/search?query={quote_plus(term)}&region=1"):
                r = self._make_request(url, max_retries=1)
                if r is not None and r.status_code == 200:
                    break
            if r is None or r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            cards = soup.find_all(["article", "div"], class_=re.compile(r"vacancy-preview-card|vacancy-card|r-serp__item_vacancy"))
            for card in cards[:30]:
                title_el = (card.find("a", class_=re.compile(r"vacancy-preview-card__title|vacancy-card__title|title"))
                            or card.find("h3"))
                if title_el and title_el.name != "a":
                    title_el = title_el.find("a") or title_el
                if not title_el:
                    continue
                title = clean_text(title_el.get_text(" "))
                if not title or not self._relevant(title):
                    continue
                company_el = card.find(class_=re.compile(r"company-name|company"))
                salary_el = card.find(class_=re.compile(r"salary"))
                href = title_el.get("href", "") if title_el.name == "a" else ""
                jobs.append({
                    "title": title,
                    "company": clean_text(company_el.get_text(" ")) if company_el else "",
                    "url": f"https://www.rabota.ru{href}" if href.startswith("/") else href,
                    "salary": clean_text(salary_el.get_text(" ")) if salary_el else "",
                    "description": "", "skills": [], "source": "Rabota.ru",
                })
            time.sleep(0.8)
        return jobs

    def scrape_prepropost(self, queries: Optional[List[str]] = None) -> List[Dict]:
        jobs = []
        for base_url in ("https://prepropost.ru/vacancies", "https://prepropost.ru/orders", "https://prepropost.ru/projects"):
            r = self._make_request(base_url, max_retries=1, timeout=10)
            if r is None or r.status_code != 200:
                break  # сайт недоступен — не ждём остальные разделы
            soup = BeautifulSoup(r.text, "html.parser")
            for card in soup.find_all("div", class_=re.compile(r"card|item|project|vacancy|order"))[:40]:
                title_el = card.find("h2") or card.find("h3") or card.find("a", class_=re.compile(r"title|name"))
                if not title_el:
                    continue
                title = clean_text(title_el.get_text(" "))
                if not title or not self._relevant(title):
                    continue
                link = title_el if title_el.name == "a" else (title_el.find("a", href=True) or card.find("a", href=True))
                href = link.get("href", "") if link else ""
                desc_el = card.find("div", class_=re.compile(r"description|text|info"))
                jobs.append({
                    "title": title, "company": "",
                    "url": f"https://prepropost.ru{href}" if href.startswith("/") else href,
                    "salary": "", "description": clean_text(desc_el.get_text(" "))[:800] if desc_el else "",
                    "skills": [], "source": "Prepropost.ru",
                })
            time.sleep(1)
        return jobs

    def scrape_careerist(self, queries: Optional[List[str]] = None) -> List[Dict]:
        jobs = []
        for term in (queries or self._queries(3)):
            r = self._make_request(f"https://careerist.ru/rabota/moskva/?keyword={quote_plus(term)}")
            if r is None or r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for card in soup.find_all("div", class_=re.compile(r"job-card|vacancy-item|item"))[:30]:
                title_el = card.find("a", class_=re.compile(r"title|name"))
                if not title_el:
                    continue
                title = clean_text(title_el.get_text(" "))
                if not title or not self._relevant(title):
                    continue
                company_el = card.find("a", class_=re.compile(r"company"))
                salary_el = card.find("div", class_=re.compile(r"salary"))
                href = title_el.get("href", "")
                jobs.append({
                    "title": title,
                    "company": clean_text(company_el.get_text(" ")) if company_el else "",
                    "url": f"https://careerist.ru{href}" if href.startswith("/") else href,
                    "salary": clean_text(salary_el.get_text(" ")) if salary_el else "",
                    "description": "", "skills": [], "source": "Careerist",
                })
            time.sleep(1)
        return jobs

    def scrape_jobcareer(self, queries: Optional[List[str]] = None) -> List[Dict]:
        jobs = []
        for term in (queries or self._queries(3)):
            slug = quote(term.replace(" ", "-"))
            r = self._make_request(f"https://moskva.jobcareer.ru/jobs/{slug}/")
            if r is None or r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for card in soup.find_all(["article", "div"], class_=re.compile(r"vacancy|job|result"))[:30]:
                title_el = card.find(["h2", "h3", "a"])
                if title_el is not None and title_el.name != "a":
                    title_el = title_el.find("a")
                if not title_el:
                    continue
                title = clean_text(title_el.get_text(" "))
                if not title or not self._relevant(title):
                    continue
                href = title_el.get("href", "")
                jobs.append({
                    "title": title, "company": "Из агрегатора JobCareer",
                    "url": href if href.startswith("http") else f"https://moskva.jobcareer.ru{href}",
                    "salary": "", "description": "", "skills": [], "source": "JobCareer",
                })
            time.sleep(1)
        return jobs

    def scrape_jobinmoscow(self, queries: Optional[List[str]] = None) -> List[Dict]:
        jobs = []
        for term in (queries or self._queries(2)):
            r = self._make_request(f"https://moscow.cataloxy.ru/board/search/?q={quote_plus(term)}")
            if r is None or r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for item in soup.find_all("div", class_=re.compile(r"item|board-item"))[:20]:
                title_el = item.find("a", class_=re.compile(r"title"))
                if not title_el:
                    continue
                title = clean_text(title_el.get_text(" "))
                if title and self._relevant(title):
                    href = title_el.get("href", "")
                    jobs.append({
                        "title": title, "company": "Локальная доска МСК",
                        "url": f"https://moscow.cataloxy.ru{href}" if href.startswith("/") else href,
                        "salary": "", "description": "", "skills": [], "source": "JobInMoscow (Cataloxy)",
                    })
            time.sleep(1)
        return jobs

    # ================================================================== общий запуск
    def get_scrapers(self) -> List[Tuple[str, Callable[[], List[Dict]]]]:
        all_scrapers = [
            ("HH.ru", lambda: self.scrape_hh_ru()),
            ("Telegram-каналы", lambda: self.scrape_telegram_channels(stats=self.tg_stats)),
            ("Habr Career", lambda: self.scrape_habr_career()),
            ("SuperJob", lambda: self.scrape_superjob()),
            ("Avito", lambda: self.scrape_avito()),
            ("TrudVsem.ru", lambda: self.scrape_trudvsem()),
            ("Rabota.ru", lambda: self.scrape_rabota()),
            ("Prepropost.ru", lambda: self.scrape_prepropost()),
            ("Careerist", lambda: self.scrape_careerist()),
            ("JobCareer", lambda: self.scrape_jobcareer()),
            ("JobInMoscow", lambda: self.scrape_jobinmoscow()),
        ]
        enabled = self.cfg.get("enabled_sources") or {}
        return [(name, fn) for name, fn in all_scrapers if enabled.get(name, False)]

    def scrape_all(self, progress: Optional[Callable[[float, str], None]] = None) -> Tuple[List[Dict], Dict[str, Dict]]:
        self.tg_stats: Dict[str, Any] = {}
        scrapers = self.get_scrapers()
        all_jobs: List[Dict] = []
        stats: Dict[str, Dict] = {}
        for i, (name, fn) in enumerate(scrapers):
            if progress:
                progress(i / max(1, len(scrapers)), f"Сбор: {name} ({i + 1}/{len(scrapers)})")
            self.log(f"[{_ts()}] 🔎 {name}…")
            t0 = time.time()
            self.last_block = None
            try:
                jobs = fn() or []
                err = None
                if not jobs and self.last_block:
                    err = self.last_block
            except Exception as e:
                jobs, err = [], f"{type(e).__name__}: {str(e)[:200]}"
                self.log(f"⚠️ {name}: {err}")
            stats[name] = {"count": len(jobs), "error": err, "seconds": round(time.time() - t0, 1),
                           "note": self.source_notes.get(name, "")}
            if name == "Telegram-каналы":
                stats[name]["channels"] = dict(self.tg_stats)
            self.log(f"   → {len(jobs)} вакансий за {stats[name]['seconds']} с")
            all_jobs.extend(jobs)
        if progress:
            progress(1.0, f"Сбор завершён: {len(all_jobs)} вакансий")
        return all_jobs, stats

    def fetch_descriptions(self, jobs: List[Dict], progress: Optional[Callable[[int, int], None]] = None) -> int:
        """Догружает полные описания (HH и Habr) для кандидатов на AI-оценку."""
        done = 0
        targets = [j for j in jobs if len(str(j.get("description") or "")) < 400
                   and (j.get("source") == "HH.ru" or j.get("source") == "Habr Career")]
        for i, job in enumerate(targets, 1):
            try:
                if job.get("source") == "HH.ru":
                    ok = self.fetch_hh_details(job)
                else:
                    ok = self._fetch_habr_details(job)
                done += int(bool(ok))
            except Exception as e:
                self.log(f"⚠️ Описание {job.get('url')}: {str(e)[:120]}")
            if progress:
                progress(i, len(targets))
            time.sleep(0.6)
        return done

    def _fetch_habr_details(self, job: Dict) -> bool:
        r = self._make_request(job.get("url", ""))
        if r is None or r.status_code != 200:
            return False
        soup = BeautifulSoup(r.text, "html.parser")
        el = soup.find(class_=re.compile(r"vacancy-description__text|style-ugc"))
        if el:
            job["description"] = html_to_text(str(el))[:6000]
            return True
        return False
