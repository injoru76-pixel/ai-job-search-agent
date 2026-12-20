# hh_parser_sync.py
"""
HH.ru через Playwright: поиск (запасной путь), проверка сессии и отклик.

ПОЧЕМУ ОТДЕЛЬНЫЙ ПРОЦЕСС: Streamlit на Windows включает WindowsSelectorEventLoopPolicy,
а Playwright (и sync, и async) не может запускать браузер под этой политикой →
NotImplementedError. Поэтому каждая операция выполняется в отдельном процессе Python
(этот же файл с ключом --worker) — там обычный цикл событий, и всё работает.

Сессия (логин) хранится в папке hh_session — создаётся скриптом login_hh.py.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
USER_DATA_DIR = os.path.join(BASE_DIR, "hh_session")
SCREENS_DIR = os.path.join(BASE_DIR, "reports", "hh_screens")

RESPONSE_BTN = ['[data-qa="vacancy-response-link-top"]', '[data-qa="vacancy-response-link-bottom"]',
                'a:has-text("Откликнуться")', 'button:has-text("Откликнуться")']
ALREADY_APPLIED = ['[data-qa="vacancy-response-link-view-topic"]', 'text=Вы откликнулись',
                   'text=Вы уже откликались', 'text=Резюме доставлено']
RELOCATION_CONFIRM = ['[data-qa="relocation-warning-confirm"]', 'button:has-text("Все равно откликнуться")',
                      'button:has-text("Всё равно откликнуться")']
POPUP = ['[data-qa="vacancy-response-popup"]', '[role="dialog"]']
LETTER_TOGGLE = ['[data-qa="vacancy-response-letter-toggle"]', 'button:has-text("Добавить сопроводительное")',
                 'a:has-text("Добавить сопроводительное")', 'button:has-text("Сопроводительное письмо")',
                 'span:has-text("Добавить сопроводительное")']
LETTER_INPUT = ['[data-qa="vacancy-response-popup-form-letter-input"]', 'textarea[name="letter"]',
                '[role="dialog"] textarea', 'textarea']
SUBMIT = ['[data-qa="vacancy-response-submit-popup"]', '[role="dialog"] button:has-text("Откликнуться")',
          'button[type="submit"]:has-text("Откликнуться")']
QUESTIONNAIRE = ['[data-qa="task-body"]', '[data-qa="employer-asking-for-test"]', 'text=Ответьте на вопросы',
                 'text=вопросы работодателя', 'text=Для отклика необходимо ответить']
SUCCESS = ['text=Резюме доставлено', 'text=Вы откликнулись', 'text=Отклик отправлен', 'text=Отклик доставлен',
           '[data-qa="vacancy-response-link-view-topic"]', '[data-qa="vacancy-response-success-standard-notification"]']
AFTER_LETTER_INPUT = ['[data-qa="vacancy-response-letter-informer"] textarea', 'textarea[name="text"]']
AFTER_LETTER_SUBMIT = ['[data-qa="vacancy-response-letter-submit"]', 'button:has-text("Отправить")']


# ====================================================================== public API (родительский процесс)
def _run_worker(action: str, payload: Dict[str, Any], timeout: int) -> Dict[str, Any]:
    fd_in, path_in = tempfile.mkstemp(prefix="hh_in_", suffix=".json")
    fd_out, path_out = tempfile.mkstemp(prefix="hh_out_", suffix=".json")
    os.close(fd_out)
    try:
        with os.fdopen(fd_in, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        proc = subprocess.run([sys.executable, os.path.abspath(__file__), "--worker", action, path_in, path_out],
                              cwd=BASE_DIR, env=env, capture_output=True, timeout=timeout, **kwargs)
        result = None
        try:
            with open(path_out, "r", encoding="utf-8") as f:
                text = f.read().strip()
            result = json.loads(text) if text else None
        except Exception:
            result = None
        if result is None:
            err = (proc.stderr or b"").decode("utf-8", "replace")[-800:]
            return {"success": False, "ok": False, "message": f"Playwright-процесс завершился без результата "
                                                               f"(код {proc.returncode}). {err}".strip()}
        return result
    except subprocess.TimeoutExpired:
        return {"success": False, "ok": False, "message": f"Превышено время ожидания ({timeout} с)"}
    finally:
        for p in (path_in, path_out):
            try:
                os.remove(p)
            except OSError:
                pass


def search_hh_vacancies(keywords: List[str], area: int = 1, pages: int = 2, headless: bool = True, remote: bool = False,
                        timeout: int = 400) -> List[Dict]:
    res = _run_worker("search", {"keywords": keywords, "area": area, "pages": pages, "headless": headless,
                                      "remote": remote}, timeout)
    if res.get("ok"):
        return res.get("jobs", [])
    raise RuntimeError(res.get("message", "ошибка поиска через Playwright"))


def apply_to_vacancy_sync(vacancy_url: str, cover_letter: str = "", headless: bool = True,
                          dry_run: bool = False, timeout: int = 240) -> Dict[str, Any]:
    """
    Отклик на вакансию HH. Возвращает словарь:
      success (bool), status: sent | already_applied | needs_manual | not_logged_in | error | dry_run_ok,
      message (str), screenshot (путь или '').
    """
    return _run_worker("apply", {"url": vacancy_url, "cover_letter": cover_letter or "",
                                 "headless": headless, "dry_run": dry_run}, timeout)


def check_hh_session(test_vacancy_url: str = "", headless: bool = True, timeout: int = 150) -> Dict[str, Any]:
    """Безопасная проверка: браузер запускается, логин в hh_session жив, у вакансии есть кнопка отклика. Ничего не отправляет."""
    return _run_worker("check", {"url": test_vacancy_url, "headless": headless}, timeout)


# ====================================================================== worker side
def _launch(p, headless: bool):
    os.makedirs(USER_DATA_DIR, exist_ok=True)
    base = dict(user_data_dir=USER_DATA_DIR, headless=headless, viewport={"width": 1366, "height": 860},
                locale="ru-RU", timezone_id="Europe/Moscow",
                args=["--disable-blink-features=AutomationControlled"])
    try:
        ctx = p.chromium.launch_persistent_context(**base)
    except Exception as e:
        text = str(e)
        if "ProcessSingleton" in text or "already in use" in text or "lock" in text.lower():
            raise RuntimeError("Папка hh_session занята другим окном браузера (например, открыт login_hh.py). "
                               "Закройте его и повторите.") from e
        if "Executable doesn't exist" in text:
            raise RuntimeError("Не установлен браузер Playwright. Выполните: venv\\Scripts\\python -m playwright install chromium") from e
        raise
    if headless:
        # В headless-режиме User-Agent содержит «HeadlessChrome» — hh.ru может показать капчу.
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            ua = page.evaluate("navigator.userAgent")
        except Exception:
            ua = ""
        if "Headless" in ua:
            ctx.close()
            ctx = p.chromium.launch_persistent_context(**base, user_agent=ua.replace("HeadlessChrome", "Chrome"))
    return ctx


def _first_visible(page, selectors: List[str], timeout_ms: int = 0):
    deadline = time.time() + timeout_ms / 1000.0
    while True:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    return loc
            except Exception:
                continue
        if time.time() >= deadline:
            return None
        page.wait_for_timeout(300)


def _screenshot(page, name: str) -> str:
    try:
        os.makedirs(SCREENS_DIR, exist_ok=True)
        path = os.path.join(SCREENS_DIR, f"{datetime.now():%Y-%m-%d_%H-%M-%S}_{name}.png")
        page.screenshot(path=path, full_page=False)
        return path
    except Exception:
        return ""


def _is_logged_in(page) -> Dict[str, Any]:
    page.goto("https://hh.ru/applicant/resumes", wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(1500)
    url = page.url
    if "captcha" in url.lower():
        return {"logged_in": False, "captcha": True, "url": url}
    logged = "/account/login" not in url and "login" not in url.split("?")[0].rsplit("/", 1)[-1]
    return {"logged_in": logged, "captcha": False, "url": url}


def _worker_check(data: Dict[str, Any]) -> Dict[str, Any]:
    from playwright.sync_api import sync_playwright
    out: Dict[str, Any] = {"ok": False, "browser_launched": False, "logged_in": False,
                           "apply_button_found": None, "message": ""}
    with sync_playwright() as p:
        ctx = _launch(p, data.get("headless", True))
        out["browser_launched"] = True
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            out["user_agent"] = page.evaluate("navigator.userAgent")
            st = _is_logged_in(page)
            out.update({"logged_in": st["logged_in"], "captcha": st["captcha"], "landing_url": st["url"]})
            if data.get("url"):
                page.goto(data["url"], wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2000)
                out["apply_button_found"] = _first_visible(page, RESPONSE_BTN, 4000) is not None
                out["already_applied"] = _first_visible(page, ALREADY_APPLIED, 0) is not None
            out["ok"] = True
            out["message"] = ("✅ Сессия HH активна" if st["logged_in"] else
                              "⚠️ Не залогинены в HH — запустите login_hh.py") + \
                             (" (hh.ru просит капчу)" if st["captcha"] else "")
        finally:
            ctx.close()
    return out


def _worker_search(data: Dict[str, Any]) -> Dict[str, Any]:
    from urllib.parse import quote_plus
    from playwright.sync_api import sync_playwright
    from hh_utils import parse_hh_serp_html
    jobs: List[Dict] = []
    terms = data.get("keywords") or []
    with sync_playwright() as p:
        ctx = _launch(p, data.get("headless", True))
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            for term in terms[:5]:
                for page_num in range(int(data.get("pages", 2))):
                    url = (f"https://hh.ru/search/vacancy?text={quote_plus(term)}&area={int(data.get('area', 1))}"
                           f"&page={page_num}&items_on_page=50&order_by=publication_time"
                           + ("&schedule=remote" if data.get("remote") else ""))
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=45000)
                        page.wait_for_timeout(2000)
                        found = parse_hh_serp_html(page.content())
                        jobs.extend(found)
                        if len(found) < 20:
                            break
                    except Exception as e:
                        print(f"HH search error {term} p{page_num}: {e}", file=sys.stderr)
                        break
        finally:
            ctx.close()
    seen, unique = set(), []
    for j in jobs:
        if j["url"] not in seen:
            seen.add(j["url"])
            unique.append(j)
    return {"ok": True, "jobs": unique}


def _worker_apply(data: Dict[str, Any]) -> Dict[str, Any]:
    from playwright.sync_api import sync_playwright
    url = data.get("url") or ""
    letter = (data.get("cover_letter") or "").strip()
    dry_run = bool(data.get("dry_run"))
    if "hh.ru/vacancy/" not in url and "hh.kz/vacancy/" not in url:
        return {"success": False, "status": "error", "message": "Это не ссылка на вакансию hh.ru"}
    with sync_playwright() as p:
        ctx = _launch(p, data.get("headless", True))
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            st = _is_logged_in(page)
            if not st["logged_in"]:
                return {"success": False, "status": "not_logged_in",
                        "message": "Вы не залогинены в HH (или нужна капча). Запустите login_hh.py и войдите вручную.",
                        "screenshot": _screenshot(page, "not_logged_in")}
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
            if _first_visible(page, ALREADY_APPLIED, 0):
                return {"success": True, "status": "already_applied", "message": "Вы уже откликались на эту вакансию"}
            btn = _first_visible(page, RESPONSE_BTN, 6000)
            if not btn:
                return {"success": False, "status": "error",
                        "message": "Кнопка «Откликнуться» не найдена (вакансия в архиве или изменилась вёрстка)",
                        "screenshot": _screenshot(page, "no_button")}
            if dry_run:
                return {"success": True, "status": "dry_run_ok",
                        "message": "Проверка пройдена: вы залогинены, кнопка отклика есть. Отклик НЕ отправлялся."}

            btn.click()
            page.wait_for_timeout(2500)

            # Предупреждение о вакансии в другом регионе/стране
            reloc = _first_visible(page, RELOCATION_CONFIRM, 1500)
            if reloc:
                reloc.click()
                page.wait_for_timeout(2000)

            # Анкета / тест работодателя → только вручную
            if "vacancy_response" in page.url or _first_visible(page, QUESTIONNAIRE, 1000):
                return {"success": False, "status": "needs_manual",
                        "message": "Работодатель просит ответить на вопросы/пройти тест — откликнитесь вручную: " + page.url,
                        "screenshot": _screenshot(page, "questionnaire")}

            popup = _first_visible(page, POPUP, 3000)
            if popup:
                if letter:
                    area = _first_visible(page, LETTER_INPUT, 800)
                    if not area:
                        toggle = _first_visible(page, LETTER_TOGGLE, 1500)
                        if toggle:
                            toggle.click()
                            page.wait_for_timeout(800)
                        area = _first_visible(page, LETTER_INPUT, 2500)
                    if not area:
                        return {"success": False, "status": "error",
                                "message": "Не нашёл поле сопроводительного письма — отклик НЕ отправлен",
                                "screenshot": _screenshot(page, "no_letter_field")}
                    area.fill(letter)
                    page.wait_for_timeout(500)
                submit = _first_visible(page, SUBMIT, 3000)
                if not submit:
                    return {"success": False, "status": "error", "message": "Кнопка отправки в окне отклика не найдена",
                            "screenshot": _screenshot(page, "no_submit")}
                submit.click()
                page.wait_for_timeout(3000)
                if "vacancy_response" in page.url or _first_visible(page, QUESTIONNAIRE, 800):
                    return {"success": False, "status": "needs_manual",
                            "message": "После отправки HH открыл анкету работодателя — завершите отклик вручную: " + page.url,
                            "screenshot": _screenshot(page, "questionnaire_after")}
            # Подтверждение отправки
            ok = _first_visible(page, SUCCESS, 10000)
            if not ok:
                return {"success": False, "status": "error",
                        "message": "Не удалось подтвердить отправку отклика — проверьте вакансию вручную",
                        "screenshot": _screenshot(page, "unconfirmed")}
            note = ""
            if letter and not popup:
                # «Отклик в один клик»: письмо добавляется уже после отправки
                area = _first_visible(page, AFTER_LETTER_INPUT, 3000)
                if area:
                    area.fill(letter)
                    send = _first_visible(page, AFTER_LETTER_SUBMIT, 2000)
                    if send:
                        send.click()
                        page.wait_for_timeout(1500)
                        note = " Сопроводительное письмо добавлено."
                    else:
                        note = " ⚠️ Письмо не отправлено (нет кнопки) — добавьте его в чате с работодателем."
                else:
                    note = " ⚠️ Поле для письма не появилось — добавьте письмо в чате с работодателем."
            return {"success": True, "status": "sent", "message": "✅ Отклик отправлен и подтверждён на странице." + note}
        except Exception as e:
            return {"success": False, "status": "error", "message": f"{type(e).__name__}: {str(e)[:300]}",
                    "screenshot": _screenshot(page, "exception")}
        finally:
            ctx.close()


def open_login_browser(timeout_minutes: int = 10) -> Dict[str, Any]:
    """Видимое окно для ручного входа в HH (вызывается из login_hh.py, не из Streamlit)."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = _launch(p, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://hh.ru/account/login", wait_until="domcontentloaded")
        print("Войдите в HH в открывшемся окне, затем просто закройте окно браузера.")
        deadline = time.time() + timeout_minutes * 60
        try:
            while time.time() < deadline:
                if not ctx.pages:
                    break
                ctx.pages[0].wait_for_timeout(1000)
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
    return check_hh_session()


WORKERS = {"check": _worker_check, "search": _worker_search, "apply": _worker_apply}


def _worker_main(argv: List[str]) -> int:
    action, path_in, path_out = argv[0], argv[1], argv[2]
    with open(path_in, "r", encoding="utf-8") as f:
        data = json.load(f)
    try:
        result = WORKERS[action](data)
    except Exception as e:
        result = {"success": False, "ok": False, "status": "error", "message": f"{type(e).__name__}: {str(e)[:400]}"}
    with open(path_out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 5 and sys.argv[1] == "--worker":
        sys.exit(_worker_main(sys.argv[2:]))
    # Ручная проверка: python hh_parser_sync.py [ссылка_на_вакансию]
    print(json.dumps(check_hh_session(sys.argv[1] if len(sys.argv) > 1 else ""), ensure_ascii=False, indent=2))
