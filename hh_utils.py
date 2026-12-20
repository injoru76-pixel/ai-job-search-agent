# hh_utils.py
"""Разбор HTML hh.ru (общий для requests-парсера и Playwright-воркера). Селекторы проверены 11.12.2026."""
import re
from typing import Dict, List, Optional

from bs4 import BeautifulSoup

HH_VACANCY_RE = re.compile(r"/vacancy/(\d+)")
_CURRENCY_RE = re.compile(r"[₽$€₸]|руб|сум|byn|kzt", re.I)


def clean_text(text: str) -> str:
    text = (text or "").replace("\u202f", " ").replace("\xa0", " ").replace("\u2009", " ")
    return re.sub(r"\s+", " ", text).strip()


def hh_vacancy_id(url: str) -> Optional[str]:
    m = HH_VACANCY_RE.search(url or "")
    return m.group(1) if m else None


def clean_hh_url(url: str) -> str:
    vid = hh_vacancy_id(url)
    return f"https://hh.ru/vacancy/{vid}" if vid else (url or "")


def is_captcha_page(html: str) -> bool:
    low = (html or "")[:200000].lower()
    return ("captcha" in low and "vacancy-serp__vacancy" not in low and 'data-qa="vacancy-description"' not in low)


def _salary_from_card(card) -> str:
    for node in card.find_all(string=_CURRENCY_RE):
        if not re.search(r"\d", node.parent.parent.get_text(" ") if node.parent and node.parent.parent else ""):
            continue
        container = node.parent.parent if node.parent is not None else None
        text = clean_text(container.get_text(" ")) if container is not None else ""
        if text and len(text) < 120 and re.search(r"\d", text):
            return text
    comp = card.find(attrs={"data-qa": re.compile(r"vacancy-serp__vacancy-compensation")})
    return clean_text(comp.get_text(" ")) if comp else ""


def parse_hh_serp_html(html: str) -> List[Dict]:
    """Карточки из выдачи https://hh.ru/search/vacancy?... ."""
    soup = BeautifulSoup(html or "", "html.parser")
    cards = soup.find_all(attrs={"data-qa": "vacancy-serp__vacancy"})
    if not cards:
        cards = soup.find_all("div", class_="vacancy-serp-item")
    jobs = []
    for card in cards:
        title_el = card.find("a", attrs={"data-qa": "serp-item__title"})
        if not title_el:
            continue
        title_text_el = card.find(attrs={"data-qa": "serp-item__title-text"})
        title = clean_text((title_text_el or title_el).get_text(" "))
        href = title_el.get("href", "")
        if href.startswith("/"):
            href = "https://hh.ru" + href
        employer = (card.find(attrs={"data-qa": "vacancy-serp__vacancy-employer-text"})
                    or card.find(attrs={"data-qa": "vacancy-serp__vacancy-employer"}))
        address = card.find(attrs={"data-qa": "vacancy-serp__vacancy-address"})
        snippet_parts = [clean_text(el.get_text(" ")) for el in card.find_all(
            attrs={"data-qa": re.compile(r"vacancy-serp__vacancy_snippet")})]
        experience = card.find(attrs={"data-qa": re.compile(r"vacancy-serp__vacancy-work-experience")})
        remote = card.find(attrs={"data-qa": "vacancy-label-work-schedule-remote"})
        extra = []
        if address:
            extra.append("Город: " + clean_text(address.get_text(" ")))
        if experience:
            extra.append(clean_text(experience.get_text(" ")))
        if remote:
            extra.append("Можно удалённо")
        jobs.append({
            "title": title,
            "company": clean_text(employer.get_text(" ")) if employer else "",
            "url": clean_hh_url(href),
            "salary": _salary_from_card(card),
            "description": " | ".join([p for p in snippet_parts if p] + extra),
            "skills": [],
            "source": "HH.ru",
        })
    return jobs


def parse_hh_vacancy_html(html: str) -> Dict[str, str]:
    """Полное описание со страницы вакансии."""
    soup = BeautifulSoup(html or "", "html.parser")
    out = {"description": "", "salary": "", "company": "", "title": ""}
    desc = soup.find(attrs={"data-qa": "vacancy-description"})
    if desc:
        for br in desc.find_all("br"):
            br.replace_with("\n")
        for li in desc.find_all("li"):
            li.insert_before("\n• ")
        out["description"] = re.sub(r"\n\s*\n+", "\n", desc.get_text(" ")).replace("\xa0", " ").strip()
        out["description"] = re.sub(r"[ \t]+", " ", out["description"])
    for key, qa in (("title", "vacancy-title"), ("company", "vacancy-company-name")):
        el = soup.find(attrs={"data-qa": qa})
        if el:
            out[key] = clean_text(el.get_text(" "))
    sal = soup.find(attrs={"data-qa": re.compile(r"vacancy-salary")})
    if sal:
        out["salary"] = clean_text(sal.get_text(" "))
    skills = [clean_text(s.get_text(" ")) for s in soup.find_all(attrs={"data-qa": re.compile(r"skills-element|bloko-tag__text")})]
    if skills:
        out["description"] += "\nКлючевые навыки: " + ", ".join(dict.fromkeys(s for s in skills if s))
    exp = soup.find(attrs={"data-qa": "vacancy-experience"})
    if exp:
        out["description"] = f"Опыт: {clean_text(exp.get_text(' '))}\n" + out["description"]
    return out


def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for li in soup.find_all("li"):
        li.insert_before("\n• ")
    text = soup.get_text(" ").replace("\xa0", " ")
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", text)).strip()
