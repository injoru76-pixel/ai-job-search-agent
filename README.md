# AI Job Search Agent

A local, privacy-first assistant for job hunting with a Streamlit web interface. It collects vacancies from HH.ru, public Telegram channels and several other job sites, scores them against **your** resume with keywords and AI (xAI / Grok, Google Gemini or any OpenAI-compatible API), keeps a SQLite history so already-seen jobs are not re-scored, exports dated Excel reports, generates AI cover letters and can apply on HH.ru via Playwright.

## Privacy-first design

* **No hardcoded API keys, resume or sources.** Everything starts empty.
* Keys, resume, sources and keywords are entered **in the web UI** and stored only on your computer in `.env`, `resume.json` and `config.json`.
* These files (plus the history database, reports and the HH browser session) are excluded from git by `.gitignore`.
* Saved keys are never shown back in plain text — the UI only shows a "Configured / Not configured" status and a masked tail.

## Features

* **Keys & notifications tab** — choose the AI provider (xAI / Grok, Google Gemini, OpenAI / OpenAI-compatible), optional model, fallback models and base URL; masked key input, connection check and model list. Optional Telegram notifications (bot token + chat id, test message). Optional HH application token. Daily auto-run via Windows Task Scheduler.
* **Resume tab** — structured form (name, desired role, experience, skills, location / remote, salary expectations, notes for cover letters), import from `.txt` / `.md` / `.json` or pasted text, raw JSON editor, Save / Clear. Works for any profession.
* **Sources & keywords tab** — HH.ru (enable, search queries with add/delete, region ID, remote-only, pages), public Telegram channels (enable, add `@channel`, `channel` or `https://t.me/channel`), other job sites with their own queries, and a keyword editor for high-priority, medium-priority and exclude words used by the keyword scoring.
* **Search tab** — batch AI scoring with a reason ("why") and "what's missing", 🆕 markers for new vacancies, filters, statuses, Excel download.
* **History tab** — all vacancies ever seen, statuses and cover letters.
* AI cover letters per vacancy, HH.ru auto-apply through a Playwright browser session, headless scheduled run (`run_scheduled.py`).

## Installation & quick start

Requires Python 3.10+.

```bash
git clone https://github.com/injoru76-pixel/ai-job-search-agent.git
cd ai-job-search-agent
python -m venv venv
# Windows: venv\Scripts\activate    Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium   # only needed for HH.ru auto-apply
streamlit run app.py
```

On Windows you can also double-click `START_AGENT.bat`.

Then in the browser:

1. **Keys & notifications** — add your AI key (optional: without a key, jobs are scored by keywords only).
2. **Resume** — fill in or import your resume.
3. **Sources & keywords** — enable at least one source, add search queries / Telegram channels and your scoring keywords.
4. **Search** — click "Start search".

Tests: `pip install pytest && python -m pytest`.

## License

MIT License — see [LICENSE](LICENSE).

---

# AI-агент поиска работы

Локальный помощник для поиска работы с веб-интерфейсом на Streamlit, построенный по принципу «сначала приватность». Он собирает вакансии с HH.ru, из публичных Telegram-каналов и с нескольких других сайтов, оценивает их относительно **вашего** резюме по ключевым словам и с помощью AI (xAI / Grok, Google Gemini или любой OpenAI-совместимый API), ведёт историю в SQLite (уже оценённые вакансии повторно не оцениваются), сохраняет отчёты Excel по датам, пишет сопроводительные письма и умеет откликаться на HH.ru через Playwright.

## Приватность

* **Никаких встроенных ключей, резюме и источников.** Всё изначально пусто.
* Ключи, резюме, источники и ключевые слова вводятся **в веб-интерфейсе** и хранятся только на вашем компьютере в `.env`, `resume.json` и `config.json`.
* Эти файлы (а также база истории, отчёты и сессия браузера HH) исключены из git через `.gitignore`.
* Сохранённые ключи не показываются открытым текстом — только статус «Настроен / Не настроен» и маска.

## Возможности

* **Вкладка «Ключи и уведомления»** — выбор AI-провайдера (xAI / Grok, Google Gemini, OpenAI / OpenAI-compatible), модель, запасные модели и Base URL; скрытый ввод ключа, проверка подключения и список моделей. Необязательные Telegram-уведомления (токен бота + chat id, тестовое сообщение). Необязательный токен приложения HH. Ежедневный автозапуск через Планировщик заданий Windows.
* **Вкладка «Резюме»** — форма (имя, желаемая должность, опыт, навыки, локация / удалёнка, зарплатные ожидания, заметки для писем), импорт из `.txt` / `.md` / `.json` или вставленного текста, редактор JSON, «Сохранить» / «Очистить». Подходит для любой профессии.
* **Вкладка «Источники и ключевые слова»** — HH.ru (включение, запросы с добавлением/удалением, ID региона, только удалёнка, число страниц), публичные Telegram-каналы (включение, добавление `@channel`, `channel` или `https://t.me/channel`), другие сайты со своими запросами и редактор ключевых слов: важные, средние и стоп-слова.
* **Вкладка «Поиск»** — пакетная AI-оценка с причиной («Почему») и списком «Чего не хватает», метки 🆕 у новых вакансий, фильтры, статусы, выгрузка в Excel.
* **Вкладка «История»** — все найденные вакансии, статусы и письма.
* Сопроводительные письма AI под вакансию, автоотклик на HH.ru через сессию браузера Playwright, запуск по расписанию без интерфейса (`run_scheduled.py`).

## Установка и быстрый старт

Нужен Python 3.10+.

```bash
git clone https://github.com/injoru76-pixel/ai-job-search-agent.git
cd ai-job-search-agent
python -m venv venv
# Windows: venv\Scripts\activate    Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium   # нужно только для откликов на HH.ru
streamlit run app.py
```

В Windows можно просто запустить `START_AGENT.bat`.

Затем в браузере:

1. **«Ключи и уведомления»** — добавьте ключ AI (необязательно: без ключа вакансии оцениваются только по ключевым словам).
2. **«Резюме»** — заполните или импортируйте резюме.
3. **«Источники и ключевые слова»** — включите хотя бы один источник, добавьте запросы / Telegram-каналы и свои ключевые слова.
4. **«Поиск»** — нажмите «Начать поиск и анализ».

Тесты: `pip install pytest && python -m pytest`.

## Лицензия

MIT — см. [LICENSE](LICENSE).
