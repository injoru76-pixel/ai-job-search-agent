# app.py — веб-интерфейс AI-агента поиска работы (Streamlit)
#
# Всё настраивается из браузера: ключи AI и Telegram (.env), резюме (resume.json),
# источники, запросы и ключевые слова (config.json). По умолчанию всё пусто.
import streamlit as st

st.set_page_config(page_title="AI Job Search Agent", page_icon="💼", layout="wide")

import io
import json
import os
from datetime import datetime, time as dtime
from typing import Any, Dict, List, Optional

import pandas as pd

import env_store
from ai_client import AUTO, PROVIDER_NAMES, PROVIDERS, AIClient, AIError, get_env_key, parse_model_list, resolve_provider
from config_manager import (ALL_SOURCES, BASE_DIR, HH_SOURCE, OTHER_SOURCES, RESUME_PATH, TG_SOURCE, active_sources,
                            add_item, ensure_dirs, load_config, load_env, normalize_tg_channel, remove_item,
                            save_config, setup_console_utf8)
from db import STATUS_LABELS, STATUSES, JobDB
from main_agent import JobSearchAgent, load_last_run, save_last_run
from resume_parser import (ResumeError, ResumeParser, clear_resume, form_to_resume, import_resume_text, load_resume,
                           resume_to_form, save_resume)

setup_console_utf8()
load_env()
ensure_dirs()


# ------------------------------------------------------------------ совместимость версий Streamlit
def _stretch() -> Dict[str, Any]:
    try:
        major, minor = (int(x) for x in st.__version__.split(".")[:2])
        if (major, minor) >= (1, 46):
            return {"width": "stretch"}
    except Exception:
        pass
    return {"use_container_width": True}


STRETCH = _stretch()


@st.cache_resource
def _db_for(path: str) -> JobDB:
    return JobDB(path)


def get_db() -> JobDB:
    from config_manager import DB_PATH
    return _db_for(DB_PATH)


ss = st.session_state
ss.cfg = load_config()  # всегда читаем актуальный config.json (его меняют вкладки настроек)
if "results" not in ss:
    ss.results = load_last_run()
ss.setdefault("apply_results", {})
ss.setdefault("ai_check", None)
ss.setdefault("models_list", None)
ss.setdefault("tg_check", None)
ss.setdefault("sched_status", None)
ss.setdefault("flash", None)
cfg: Dict[str, Any] = ss.cfg

PROVIDER_OPTIONS = [AUTO] + PROVIDER_NAMES
PROVIDER_LABELS = {AUTO: "Авто (по ключам в .env)", "Grok (xAI)": "xAI / Grok",
                   "Google Gemini": "Google Gemini", "OpenAI / Compatible": "OpenAI / OpenAI-compatible"}


def make_ai(c: Dict[str, Any]) -> AIClient:
    provider = resolve_provider(c["ai_provider"])
    fallbacks = parse_model_list(c.get("ai_fallback_models", "")) or None
    base_url = env_store.get_value("OPENAI_BASE_URL") or c.get("openai_base_url")
    return AIClient(provider=provider, api_key=None, model=c.get("ai_model") or None,
                    fallback_models=fallbacks,
                    base_url=base_url if provider == "OpenAI / Compatible" else None,
                    verify_ssl=c.get("ai_ssl_verify", True))


def flash(kind: str, text: str) -> None:
    ss.flash = (kind, text)


def show_flash() -> None:
    if ss.flash:
        kind, text = ss.flash
        getattr(st, kind, st.info)(text)
        ss.flash = None


def resume_state():
    try:
        p = ResumeParser()
        return p, None
    except ResumeError as e:
        return None, str(e)


# ================================================================== SIDEBAR (статус настройки)
with st.sidebar:
    st.header("⚙️ Статус настройки")
    for prov in PROVIDER_NAMES:
        key, env_name = get_env_key(prov)
        (st.success if key else st.caption)(("✅ " if key else "⬜ ") + f"{PROVIDER_LABELS[prov]}: "
                                            + ("ключ задан" if key else "не настроен"))
    rp, rerr = resume_state()
    if rerr:
        st.error("📄 Резюме: ошибка чтения")
    elif rp.is_empty:
        st.caption("⬜ Резюме: не заполнено")
    else:
        st.success("✅ Резюме: заполнено")
    act = active_sources(cfg)
    (st.success if act else st.caption)(("✅ " if act else "⬜ ") + f"Источники: {', '.join(act) if act else 'не добавлены'}")
    tg_ok = env_store.is_configured("TELEGRAM_BOT_TOKEN") and env_store.is_configured("TELEGRAM_CHAT_ID")
    st.caption(("✅" if tg_ok else "⬜") + " Telegram-уведомления: " + ("настроены" if tg_ok else "не настроены"))
    st.divider()
    st.caption("Ключи, резюме и источники настраиваются во вкладках справа. "
               "Всё хранится только локально (.env, resume.json, config.json) и не попадает в git.")
    st.caption(f"Open Source · Streamlit {st.__version__}")

# ================================================================== helpers
def find_job(uid: str) -> Optional[Dict[str, Any]]:
    for j in (ss.results or {}).get("jobs", []):
        if j.get("uid") == uid:
            return j
    return None


def jobs_dataframe(jobs: List[Dict[str, Any]]) -> pd.DataFrame:
    rows = []
    for j in jobs:
        ai = j.get("ai_score") if j.get("ai_status") in ("ok", "cached") else None
        rows.append({
            "Новая": "🆕" if j.get("is_new") else "",
            "Должность": j.get("title", ""),
            "Компания": j.get("company", ""),
            "Итог": float(j.get("combined_score") or 0),
            "AI": float(ai) if ai is not None else None,
            "Слова": float(j.get("keyword_score") or 0),
            "Почему (AI)": j.get("ai_reason") or ("—" if j.get("ai_status") == "not_scored" else ""),
            "Чего не хватает": j.get("ai_missing") or "",
            "Зарплата": j.get("salary") or "",
            "Источник": j.get("source") or "",
            "Статус": STATUS_LABELS.get(j.get("status") or "new", ""),
            "Ссылка": j.get("url") or "",
        })
    return pd.DataFrame(rows)


TABLE_CONFIG = {
    "Итог": st.column_config.ProgressColumn("Итог, %", min_value=0, max_value=100, format="%.0f"),
    "AI": st.column_config.NumberColumn("AI, %", format="%.0f"),
    "Слова": st.column_config.NumberColumn("Слова, %", format="%.0f"),
    "Ссылка": st.column_config.LinkColumn("Ссылка", display_text="Открыть"),
    "Почему (AI)": st.column_config.TextColumn("Почему (AI)", width="large"),
}


def df_to_excel_bytes(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    df.to_excel(buf, index=False)
    return buf.getvalue()


def update_status(job: Dict[str, Any], status: str) -> None:
    get_db().set_status(job["url_norm"], status)
    job["status"] = status
    save_last_run(ss.results)


def render_ai_stats(stats: Dict[str, Any]) -> None:
    if not stats or not stats.get("provider"):
        st.info("AI-оценка не выполнялась (нет ключа или AI выключен) — результаты только по ключевым словам.")
        return
    c = st.columns(5)
    c[0].metric("AI-провайдер", stats.get("provider") or "—")
    c[1].metric("Модель", stats.get("last_model_used") or stats.get("model") or "—")
    c[2].metric("Оценено AI", stats.get("scored_ok", 0))
    c[3].metric("Взято из истории", stats.get("cached", 0))
    c[4].metric("Сбоев AI-запросов", stats.get("error_count", 0))
    if stats.get("scored_failed"):
        st.error(f"❗ {stats['scored_failed']} вакансий не удалось оценить AI — у них итог = баллы по словам. "
                 f"Последняя ошибка: {stats.get('last_error')}")
    elif stats.get("error_count"):
        st.warning(f"Были сбои AI (сработали повторы/запасные модели). Последний: {stats.get('last_error')}")
    if stats.get("errors"):
        with st.expander("Журнал ошибок AI"):
            st.code("\n".join(stats["errors"]))


def render_job_actions(job: Dict[str, Any]) -> None:
    uid = job["uid"]
    st.markdown(f"#### {job.get('title')}")
    st.markdown(f"🏢 **{job.get('company') or '—'}** · 💰 {job.get('salary') or 'з/п не указана'} · "
                f"📍 {job.get('source')} · 🎯 **{job.get('combined_score', 0):.0f}%**"
                + (f" (AI {job['ai_score']:.0f}%, слова {job.get('keyword_score', 0):.0f}%)"
                   if job.get("ai_score") is not None and job.get("ai_status") in ("ok", "cached") else ""))
    if job.get("url"):
        st.markdown(f"[🔗 Открыть вакансию]({job['url']})")
    if job.get("ai_reason"):
        st.info(f"**AI:** {job['ai_reason']}" + (f"\n\n**Не хватает:** {job['ai_missing']}" if job.get("ai_missing") else ""))
    if job.get("description"):
        with st.expander("Описание вакансии"):
            st.write(job["description"][:6000])

    # --- статус
    c1, c2 = st.columns([3, 1])
    current = job.get("status") or "new"
    new_status = c1.selectbox("Статус", STATUSES, index=STATUSES.index(current) if current in STATUSES else 0,
                              format_func=lambda s: STATUS_LABELS[s], key=f"status_{uid}")
    c2.write("")
    if c2.button("Сохранить статус", key=f"save_status_{uid}", **STRETCH):
        update_status(job, new_status)
        st.toast("Статус сохранён")
        st.rerun()

    # --- сопроводительное письмо (кнопка ДО текстового поля — так можно записать текст в его состояние)
    letter_key = f"cl_{uid}"
    if letter_key not in ss:
        saved = get_db().get_job(job["url_norm"]) if job.get("url_norm") else None
        ss[letter_key] = (saved or {}).get("cover_letter") or ""
    if st.button("✍️ Сгенерировать сопроводительное письмо", key=f"gen_{uid}"):
        try:
            with st.spinner("AI пишет письмо…"):
                ai = make_ai(ss.cfg)
                profile = ResumeParser().create_profile()
                ss[letter_key] = ai.generate_cover_letter(profile, job, ResumeParser().name)
                get_db().save_cover_letter(job["url_norm"], ss[letter_key])
        except (AIError, ResumeError) as e:
            st.error(f"Не удалось сгенерировать письмо: {e}")
        except Exception as e:
            st.error(f"Ошибка: {e}")
    st.text_area("Сопроводительное письмо (можно редактировать)", key=letter_key, height=220)

    # --- отклик
    is_hh = "hh.ru/vacancy/" in (job.get("url") or "")
    if is_hh:
        c1, c2, c3 = st.columns([2, 2, 2])
        visible = c3.checkbox("Показывать окно браузера", key=f"visible_{uid}")
        if c1.button("📤 Откликнуться на HH", type="primary", key=f"apply_{uid}", **STRETCH):
            from hh_parser_sync import apply_to_vacancy_sync
            with st.spinner("Отправляю отклик через браузер (до 1–2 минут)…"):
                res = apply_to_vacancy_sync(job["url"], ss.get(letter_key, ""), headless=not visible)
            ss.apply_results[uid] = res
            if res.get("success") and res.get("status") in ("sent", "already_applied"):
                update_status(job, "applied")
        if c2.button("🧪 Проверить без отправки", key=f"dry_{uid}", **STRETCH):
            from hh_parser_sync import apply_to_vacancy_sync
            with st.spinner("Проверяю сессию и кнопку отклика…"):
                ss.apply_results[uid] = apply_to_vacancy_sync(job["url"], "", headless=not visible, dry_run=True)
        res = ss.apply_results.get(uid)
        if res:
            (st.success if res.get("success") else st.error)(res.get("message", ""))
            if res.get("screenshot"):
                st.caption(f"Скриншот: {res['screenshot']}")
            if res.get("status") == "not_logged_in":
                st.info("Запустите в папке бота: venv\\Scripts\\python login_hh.py — войдите в HH и закройте окно.")
    else:
        st.caption("Автоотклик работает только для hh.ru. Здесь откройте ссылку и вставьте письмо вручную.")


def render_results(results: Dict[str, Any]) -> None:
    jobs = results.get("jobs") or []
    cfg_now = ss.cfg
    st.caption(f"Последний поиск: {results.get('finished_at', '?')} · {results.get('duration_min', '?')} мин")
    c = st.columns(4)
    c[0].metric("Найдено (сырых)", results.get("raw_count", len(jobs)))
    c[1].metric("Уникальных", len(jobs))
    c[2].metric("🆕 Новых", results.get("new_count", 0))
    c[3].metric(f"≥ {cfg_now['min_match_score']}%", sum(1 for j in jobs if j.get("combined_score", 0) >= cfg_now["min_match_score"]))
    render_ai_stats(results.get("ai_stats") or {})

    with st.expander("Источники"):
        rows = []
        for name, s in (results.get("source_stats") or {}).items():
            rows.append({"Источник": name, "Вакансий": s.get("count", 0), "Секунд": s.get("seconds"),
                         "Способ": s.get("note", ""), "Ошибка": s.get("error") or ""})
        if rows:
            st.dataframe(pd.DataFrame(rows), hide_index=True, **STRETCH)
        channels = (results.get("source_stats") or {}).get("Telegram-каналы", {}).get("channels") or {}
        if channels:
            st.dataframe(pd.DataFrame([{"Канал": k, "Постов просмотрено": v.get("posts"), "Отобрано": v.get("kept"),
                                        "Ошибка": v.get("error") or ""} for k, v in channels.items()]),
                         hide_index=True, **STRETCH)

    f1, f2, f3 = st.columns([2, 1, 2])
    min_show = f1.slider("Показывать от, %", 0, 100, int(cfg_now["min_match_score"]), 5, key="f_min")
    only_new = f2.checkbox("Только 🆕", key="f_new")
    query = f3.text_input("Поиск по названию/компании", key="f_query").strip().lower()
    shown = [j for j in jobs if j.get("combined_score", 0) >= min_show
             and (not only_new or j.get("is_new"))
             and (not query or query in (j.get("title", "") + " " + j.get("company", "")).lower())]
    if not shown:
        st.warning(f"Нет вакансий с совпадением от {min_show}%. Уменьшите порог.")
        return
    df = jobs_dataframe(shown)
    st.dataframe(df, column_config=TABLE_CONFIG, hide_index=True, height=min(700, 40 + 35 * len(df)), **STRETCH)

    d1, d2 = st.columns(2)
    d1.download_button("📥 Скачать показанное (Excel)", data=df_to_excel_bytes(df),
                       file_name=f"jobs_selection_{datetime.now():%Y-%m-%d_%H-%M}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       on_click="ignore", **STRETCH)
    report = (results.get("reports") or {}).get("report")
    if report and os.path.exists(report):
        with open(report, "rb") as fh:
            d2.download_button("📥 Полный отчёт последнего поиска", data=fh.read(), file_name=os.path.basename(report),
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                               on_click="ignore", **STRETCH)

    st.divider()
    st.subheader("📨 Работа с вакансией")
    uids = [j["uid"] for j in shown if j.get("uid")]
    labels = {j["uid"]: f"{'🆕 ' if j.get('is_new') else ''}{j.get('combined_score', 0):.0f}% | "
                        f"{j.get('title', '')[:70]} | {j.get('company', '')[:40]} | {j.get('source', '')}"
              for j in shown if j.get("uid")}
    if ss.get("sel_uid") not in uids:
        ss.sel_uid = uids[0]
    uid = st.selectbox("Вакансия", uids, format_func=lambda u: labels.get(u, u), key="sel_uid")
    job = find_job(uid)
    if job:
        if (job.get("status") or "new") == "new" and job.get("url_norm"):
            get_db().set_status(job["url_norm"], "viewed")
            job["status"] = "viewed"
        render_job_actions(job)




# ================================================================== MAIN
st.title("🤖 AI-агент поиска работы")
show_flash()
tab_search, tab_history, tab_resume, tab_sources, tab_keys = st.tabs(
    ["🚀 Поиск", "📚 История", "📄 Резюме", "🔎 Источники и ключевые слова", "🔑 Ключи и уведомления"])

# ------------------------------------------------------------------ Поиск
with tab_search:
    rp, rerr = resume_state()
    act = active_sources(cfg)
    if rerr:
        st.error(f"❌ {rerr}")
    elif rp.is_empty:
        st.info("📄 Резюме пока не заполнено — заполните его во вкладке «Резюме». "
                "Без резюме поиск работает, но AI-оценка и письма будут менее точными, "
                "а оценка по словам использует только ключевые слова из вкладки «Источники».")
    if not act:
        st.warning("🔎 Источники не добавлены. Добавьте хотя бы один источник во вкладке "
                   "«Источники и ключевые слова», чтобы начать поиск. / Add at least one source in the Sources tab to start searching.")

    ai_preview = make_ai(cfg)
    use_ai = st.checkbox("Использовать AI-оценку", value=True, key="w_use_ai")
    if use_ai and not ai_preview.has_key:
        st.warning(f"Нет ключа для {PROVIDER_LABELS.get(ai_preview.provider, ai_preview.provider)} — "
                   "поиск пройдёт с оценкой только по ключевым словам. Ключ можно добавить во вкладке «Ключи и уведомления».")
    st.caption("Не нажимайте другие кнопки во время поиска — Streamlit прервёт выполнение. "
               "Результаты сохраняются и переживают перезагрузку страницы.")
    if st.button("🚀 Начать поиск и анализ", type="primary", disabled=(not act) or bool(rerr), **STRETCH):
        progress = st.progress(0.0, text="Запуск…")
        log_box = st.empty()
        lines: List[str] = []

        def ui_log(msg: str) -> None:
            print(msg, flush=True)
            lines.append(str(msg))
            log_box.code("\n".join(lines[-14:]))

        def ui_progress(frac: float, text: str) -> None:
            progress.progress(frac, text=text)

        try:
            ai = ai_preview if (use_ai and ai_preview.has_key) else None
            agent = JobSearchAgent(cfg, ai_client=ai, log=ui_log, progress=ui_progress, db=get_db())
            ss.results = agent.run(use_ai=ai is not None, reevaluate_old=cfg["reevaluate_old"])
            ss.apply_results = {}
            st.rerun()
        except ResumeError as e:
            st.error(f"❌ {e}")
        except Exception as e:
            st.error(f"❌ Ошибка во время поиска: {e}")
            st.exception(e)

    if ss.results:
        render_results(ss.results)
    else:
        st.info("Нажмите «Начать поиск и анализ».")

# ------------------------------------------------------------------ История
with tab_history:
    db = get_db()
    s = db.stats()
    c = st.columns(5)
    c[0].metric("Всего в истории", s["total"])
    c[1].metric("Оценено AI", s["ai_scored"])
    c[2].metric("Откликов", s["applied"])
    c[3].metric("Просмотрено", s["viewed"])
    c[4].metric("Не подходит", s["rejected"])
    h1, h2, h3 = st.columns([1, 1, 2])
    h_status = h1.selectbox("Статус", ["all"] + STATUSES, format_func=lambda x: "Все" if x == "all" else STATUS_LABELS[x], key="h_status")
    h_min = h2.number_input("От, %", 0, 100, 0, 5, key="h_min")
    h_q = h3.text_input("Поиск", key="h_q")
    hist = db.get_history(None if h_status == "all" else h_status, h_min, 2000, h_q)
    if hist:
        hdf = pd.DataFrame([{
            "Должность": h.get("title"), "Компания": h.get("company"),
            "Итог": float(h.get("combined_score") or h.get("keyword_score") or 0),
            "AI": h.get("ai_score"), "Почему (AI)": h.get("ai_reason") or "",
            "Статус": STATUS_LABELS.get(h.get("status") or "new", ""), "Источник": h.get("source"),
            "Впервые": h.get("first_seen"), "Отклик": h.get("applied_at") or "", "Ссылка": h.get("url"),
        } for h in hist])
        st.dataframe(hdf, column_config=TABLE_CONFIG, hide_index=True, height=500, **STRETCH)
        st.download_button("📥 История в Excel", data=df_to_excel_bytes(hdf),
                           file_name=f"jobs_history_{datetime.now():%Y-%m-%d_%H-%M}.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", on_click="ignore")
        hopts = {h["url_norm"]: f"{(h.get('title') or '')[:70]} | {(h.get('company') or '')[:40]} | "
                                f"{STATUS_LABELS.get(h.get('status') or 'new', '')}" for h in hist}
        hc1, hc2, hc3 = st.columns([4, 2, 1])
        h_sel = hc1.selectbox("Изменить статус вакансии", list(hopts), format_func=lambda u: hopts[u], key="h_sel")
        h_new = hc2.selectbox("Новый статус", STATUSES, format_func=lambda x: STATUS_LABELS[x], key="h_new_status")
        hc3.write("")
        if hc3.button("OK", key="h_save"):
            db.set_status(h_sel, h_new)
            for j in (ss.results or {}).get("jobs", []):
                if j.get("url_norm") == h_sel:
                    j["status"] = h_new
            if ss.results:
                save_last_run(ss.results)
            st.toast("Статус обновлён")
            st.rerun()
    else:
        st.info("История пуста — запустите поиск.")


# ------------------------------------------------------------------ Резюме
def _load_resume_safe():
    try:
        return load_resume(), None
    except ResumeError as e:
        return {}, str(e)


with tab_resume:
    st.subheader("📄 Резюме")
    st.caption("Хранится только локально в resume.json. Используется для AI-оценки, сопроводительных писем "
               "и (если вы не задали свои ключевые слова) для оценки по словам.")
    data, err = _load_resume_safe()
    if err:
        st.error(f"❌ {err} Исправьте файл или очистите резюме.")
    rp, _ = resume_state()
    if not err and (rp is None or rp.is_empty):
        st.info("Резюме пока пустое. Заполните форму ниже или загрузите файл (.txt, .md, .json) / вставьте текст.")

    form_vals = resume_to_form(data)
    rev = ss.setdefault("resume_rev", 0)
    with st.form(f"resume_form_{rev}"):
        c1, c2 = st.columns(2)
        f_name = c1.text_input("Имя (необязательно, для подписи в письмах)", form_vals["name"])
        f_role = c2.text_input("Желаемая должность", form_vals["desired_role"])
        f_exp = st.text_area("Опыт и о себе", form_vals["experience"], height=180)
        f_skills = st.text_area("Навыки и инструменты (через запятую или по одному в строке)", form_vals["skills"], height=90)
        c3, c4 = st.columns(2)
        f_loc = c3.text_input("Локация / формат работы (город, удалёнка, гибрид)", form_vals["location"])
        f_sal = c4.text_input("Зарплатные ожидания", form_vals["salary_expectation"])
        f_notes = st.text_area("Дополнительно для AI (что важно учесть в письмах)", form_vals["notes"], height=80)
        saved = st.form_submit_button("💾 Сохранить резюме", type="primary")
    if saved:
        new_data = form_to_resume({"name": f_name, "desired_role": f_role, "experience": f_exp, "skills": f_skills,
                                   "location": f_loc, "salary_expectation": f_sal, "notes": f_notes}, data)
        save_resume(new_data)
        ss.resume_rev += 1
        flash("success", "✅ Резюме сохранено в resume.json")
        st.rerun()

    st.divider()
    st.markdown("#### 📥 Импорт резюме из файла или текста")
    up = st.file_uploader("Файл резюме (.txt, .md, .json)", type=["txt", "md", "json"], key=f"resume_upload_{rev}")
    pasted = st.text_area("…или вставьте текст / JSON резюме", height=150, key=f"resume_paste_{rev}")
    ic1, ic2 = st.columns(2)
    if ic1.button("Импортировать и сохранить", **STRETCH):
        try:
            if up is not None:
                imported = import_resume_text(up.getvalue().decode("utf-8-sig", "replace"), up.name, data)
            else:
                imported = import_resume_text(pasted, "", data)
            save_resume(imported)
            ss.resume_rev += 1
            flash("success", "✅ Резюме импортировано и сохранено")
            st.rerun()
        except ResumeError as e:
            st.error(f"❌ {e}")
    confirm = ic2.checkbox("Подтверждаю очистку резюме", key=f"resume_clear_confirm_{rev}")
    if ic2.button("🗑️ Очистить резюме", disabled=not confirm, **STRETCH):
        clear_resume()
        ss.resume_rev += 1
        flash("success", "Резюме очищено")
        st.rerun()

    if data:
        with st.expander("👀 Как резюме видит AI"):
            st.text(ResumeParser().create_profile() if not err else "")
        with st.expander("🧾 resume.json (расширенное редактирование)"):
            raw = st.text_area("JSON", json.dumps(data, ensure_ascii=False, indent=2), height=350, key=f"resume_json_{rev}")
            if st.button("💾 Сохранить JSON", key="resume_json_save"):
                try:
                    parsed = json.loads(raw)
                    if not isinstance(parsed, dict):
                        raise ValueError("нужен JSON-объект { ... }")
                    save_resume(parsed)
                    ss.resume_rev += 1
                    flash("success", "✅ resume.json сохранён")
                    st.rerun()
                except (json.JSONDecodeError, ValueError) as e:
                    st.error(f"Не сохранено — ошибка JSON: {e}")

# ------------------------------------------------------------------ Источники и ключевые слова
def list_editor(field: str, label: str, placeholder: str, help_text: str = "") -> None:
    """Поле ввода + «Добавить», список с кнопками «Удалить». Сохраняет config.json сразу."""
    c = load_config()
    a, b = st.columns([5, 1])
    val = a.text_input(label, key=f"add_{field}", placeholder=placeholder, help=help_text or None,
                       label_visibility="visible")
    b.write("")
    if b.button("➕ Добавить", key=f"btn_add_{field}", **STRETCH):
        if add_item(c, field, val):
            save_config(c)
            ss[f"clear_add_{field}"] = True
            st.rerun()
        else:
            st.warning("Пустое, некорректное или уже добавленное значение.")
    items = c.get(field) or []
    if not items:
        st.caption("— список пуст —")
    for i, item in enumerate(items):
        x, y = st.columns([6, 1])
        x.markdown(f"• {item}")
        if y.button("✖", key=f"del_{field}_{i}", help=f"Удалить «{item}»"):
            remove_item(c, field, item)
            save_config(c)
            st.rerun()


# очистка полей ввода после добавления (до создания виджетов)
for _f in ("search_queries", "other_queries", "telegram_channels", "keywords_high", "keywords_medium", "keywords_exclude"):
    if ss.pop(f"clear_add_{_f}", False):
        ss.pop(f"add_{_f}", None)

with tab_sources:
    st.subheader("🔎 Источники вакансий")
    st.caption("По умолчанию ничего не добавлено. Добавьте свои запросы и каналы — изменения сохраняются сразу в config.json.")
    c = load_config()

    with st.container(border=True):
        en_hh = st.toggle("HH.ru", value=bool(c["enabled_sources"].get(HH_SOURCE)), key="src_hh")
        if en_hh != bool(c["enabled_sources"].get(HH_SOURCE)):
            c["enabled_sources"][HH_SOURCE] = en_hh
            save_config(c)
            st.rerun()
        list_editor("search_queries", "Поисковый запрос HH.ru", "например: python developer")
        r1, r2, r3, r4 = st.columns([2, 1, 1, 1])
        city = r1.text_input("Город / регион (для справки)", c["region"]["city"], key="hh_city")
        area = r2.number_input("HH area (ID региона)", 1, 100000, int(c["region"]["hh_area"]), key="hh_area",
                               help="113 — вся Россия, 1 — Москва, 2 — Санкт-Петербург")
        pages = r3.number_input("Страниц на запрос", 1, 10, int(c["hh_pages"]), key="hh_pages")
        remote = r4.checkbox("Только удалёнка", bool(c["hh_remote_only"]), key="hh_remote")
        if st.button("💾 Сохранить параметры HH", key="hh_save"):
            c = load_config()
            c["region"] = {"city": city.strip(), "hh_area": int(area)}
            c["hh_pages"] = int(pages)
            c["hh_remote_only"] = bool(remote)
            save_config(c)
            flash("success", "✅ Параметры HH.ru сохранены")
            st.rerun()

    with st.container(border=True):
        en_tg = st.toggle("Telegram-каналы (публичные)", value=bool(c["enabled_sources"].get(TG_SOURCE)), key="src_tg")
        if en_tg != bool(c["enabled_sources"].get(TG_SOURCE)):
            c["enabled_sources"][TG_SOURCE] = en_tg
            save_config(c)
            st.rerun()
        list_editor("telegram_channels", "Канал", "@channel, channel или https://t.me/channel",
                    "Читается публичное веб-превью t.me/s/<канал>")
        t1, t2, t3 = st.columns(3)
        tg_days = t1.number_input("Посты не старше (дней)", 1, 365, int(c["telegram_days"]), key="tg_days")
        tg_pages = t2.number_input("Страниц на канал", 1, 20, int(c["telegram_pages_per_channel"]), key="tg_pages")
        tg_filter = t3.checkbox("Отбирать посты по ключевым словам/запросам", bool(c["telegram_filter_keywords"]), key="tg_filter")
        if st.button("💾 Сохранить параметры Telegram", key="tg_save"):
            c = load_config()
            c["telegram_days"] = int(tg_days)
            c["telegram_pages_per_channel"] = int(tg_pages)
            c["telegram_filter_keywords"] = bool(tg_filter)
            save_config(c)
            flash("success", "✅ Параметры Telegram сохранены")
            st.rerun()

    with st.container(border=True):
        st.markdown("**Другие сайты**")
        st.caption("Ищут по запросам ниже; если список пуст — по запросам HH.ru. Некоторые сайты могут блокировать автоматические запросы.")
        cols = st.columns(3)
        changed = False
        for i, name in enumerate(OTHER_SOURCES):
            v = cols[i % 3].checkbox(name, bool(c["enabled_sources"].get(name)), key=f"src_other_{i}")
            if v != bool(c["enabled_sources"].get(name)):
                c["enabled_sources"][name] = v
                changed = True
        if changed:
            save_config(c)
            st.rerun()
        list_editor("other_queries", "Запрос для других сайтов (необязательно)", "например: data analyst")
        mq = st.number_input("Сколько запросов отправлять на каждый сайт", 1, 50, int(c["max_queries_per_source"]), key="max_q")
        if int(mq) != int(c["max_queries_per_source"]) and st.button("💾 Сохранить", key="max_q_save"):
            c = load_config()
            c["max_queries_per_source"] = int(mq)
            save_config(c)
            st.rerun()

    st.divider()
    st.subheader("🎯 Ключевые слова для оценки")
    st.caption("Работают для любой профессии. Если оба списка (важные и средние) пусты, используются навыки и должность из резюме; "
               "если и их нет — все вакансии получают нейтральную оценку по словам, и решает AI.")
    k1, k2, k3 = st.columns(3)
    with k1:
        st.markdown("**Важные (высокий приоритет)**")
        list_editor("keywords_high", "Важное слово / фраза", "например: python backend")
    with k2:
        st.markdown("**Средние**")
        list_editor("keywords_medium", "Среднее слово / фраза", "например: docker")
    with k3:
        st.markdown("**Стоп-слова (исключить)**")
        list_editor("keywords_exclude", "Стоп-слово", "например: intern")

    st.divider()
    st.subheader("⚖️ Параметры оценки")
    c = load_config()
    p1, p2, p3, p4 = st.columns(4)
    min_score = p1.slider("Минимальный % совпадения", 0, 100, int(c["min_match_score"]), 5, key="p_min")
    ai_limit = p2.number_input("Лимит AI-оценки", 0, 300, int(c["ai_limit"]), 5, key="p_limit")
    batch = p3.number_input("Вакансий в одном AI-запросе", 1, 15, int(c["batch_size"]), 1, key="p_batch")
    kw_w = p4.slider("Вес ключевых слов в итоге", 0.0, 1.0, float(c["keyword_weight"]), 0.1, key="p_kw")
    q1, q2 = st.columns(2)
    fetch_desc = q1.checkbox("Догружать полные описания (HH, Habr)", bool(c["fetch_full_descriptions"]), key="p_fetch")
    reeval = q2.checkbox("Переоценивать уже оценённые AI вакансии", bool(c["reevaluate_old"]), key="p_reeval")
    if st.button("💾 Сохранить параметры оценки", key="p_save"):
        c = load_config()
        c.update({"min_match_score": int(min_score), "ai_limit": int(ai_limit), "batch_size": int(batch),
                  "keyword_weight": float(kw_w), "fetch_full_descriptions": bool(fetch_desc), "reevaluate_old": bool(reeval)})
        save_config(c)
        flash("success", "✅ Параметры оценки сохранены")
        st.rerun()

# ------------------------------------------------------------------ Ключи и уведомления
with tab_keys:
    st.subheader("🤖 AI-провайдер и ключи")
    st.caption("Ключи сохраняются только в локальный файл .env (исключён из git). Сохранённые ключи не показываются открытым текстом.")
    c = load_config()
    prov = st.selectbox("Провайдер", PROVIDER_OPTIONS,
                        index=PROVIDER_OPTIONS.index(c["ai_provider"]) if c["ai_provider"] in PROVIDER_OPTIONS else 0,
                        format_func=lambda p: PROVIDER_LABELS[p], key="k_provider")
    active = resolve_provider(prov)
    info = PROVIDERS[active]
    env_name = env_store.PROVIDER_ENV[active]
    if prov == AUTO:
        st.caption(f"Сейчас выбран: **{PROVIDER_LABELS[active]}**")
    if env_store.is_configured(env_name):
        st.success(f"✅ {PROVIDER_LABELS[active]}: настроен (ключ {env_store.mask(env_store.get_value(env_name))})")
    else:
        st.warning(f"⬜ {PROVIDER_LABELS[active]}: не настроен. Получить ключ: {info['key_url']}")

    with st.form("ai_keys_form", clear_on_submit=True):
        new_key = st.text_input(f"API-ключ для {PROVIDER_LABELS[active]} ({env_name})", type="password",
                                placeholder="оставьте пустым, чтобы не менять сохранённый ключ")
        m1, m2 = st.columns(2)
        model = m1.text_input("Модель (необязательно)", c["ai_model"], placeholder=info["default_model"])
        fallbacks = m2.text_input("Запасные модели через запятую (необязательно)", c["ai_fallback_models"],
                                  placeholder=", ".join(info["fallbacks"]))
        base_url = st.text_input("Base URL (для OpenAI / OpenAI-compatible)",
                                 env_store.get_value("OPENAI_BASE_URL") or c["openai_base_url"],
                                 help="OpenAI: https://api.openai.com/v1 · OpenRouter: https://openrouter.ai/api/v1 · локальные серверы: http://localhost:1234/v1")
        if st.form_submit_button("💾 Сохранить", type="primary"):
            updates: Dict[str, Any] = {"AI_PROVIDER": prov}
            if new_key.strip():
                updates[env_name] = new_key.strip()
            if prov == "OpenAI / Compatible" or base_url.strip():
                updates["OPENAI_BASE_URL"] = base_url.strip()
            env_store.update_env(updates)
            c = load_config()
            c.update({"ai_provider": prov, "ai_model": model.strip(), "ai_fallback_models": fallbacks.strip(),
                      "openai_base_url": base_url.strip() or c["openai_base_url"]})
            save_config(c)
            ss.ai_check = None
            flash("success", "✅ Настройки AI сохранены")
            st.rerun()
    kc1, kc2, kc3 = st.columns(3)
    if kc1.button("🔌 Проверить подключение", **STRETCH):
        try:
            ss.ai_check = ("ok", make_ai(load_config()).test_connection())
        except Exception as e:
            ss.ai_check = ("error", str(e))
    if kc2.button("📋 Список моделей", **STRETCH):
        try:
            ss.models_list = make_ai(load_config()).list_models()
        except Exception as e:
            ss.ai_check = ("error", f"Список моделей: {e}")
            ss.models_list = None
    if kc3.button(f"🗑️ Удалить ключ {PROVIDER_LABELS[active]}", **STRETCH):
        env_store.update_env({env_name: None})
        for alt in info["env"]:
            env_store.update_env({alt: None})
        flash("success", "Ключ удалён из .env")
        st.rerun()
    if ss.ai_check:
        (st.success if ss.ai_check[0] == "ok" else st.error)(ss.ai_check[1])
    if ss.models_list:
        with st.expander(f"Доступные модели ({len(ss.models_list)})"):
            st.code("\n".join(ss.models_list))

    with st.expander("Статус всех ключей"):
        for n, s_ in env_store.status().items():
            st.write(f"{'✅' if s_['configured'] else '⬜'} {n}: {'настроен ' + str(s_['masked']) if s_['configured'] else 'не настроен'}")

    st.divider()
    st.subheader("📨 Telegram-уведомления (необязательно)")
    st.caption("Создайте бота у @BotFather и узнайте chat id (например, через @userinfobot).")
    c = load_config()
    tg_ready = env_store.is_configured("TELEGRAM_BOT_TOKEN") and env_store.is_configured("TELEGRAM_CHAT_ID")
    (st.success if tg_ready else st.info)("✅ Telegram настроен" if tg_ready else "⬜ Telegram не настроен")
    with st.form("tg_form", clear_on_submit=True):
        t1, t2 = st.columns(2)
        tg_token = t1.text_input("Bot token", type="password", placeholder="оставьте пустым, чтобы не менять")
        tg_chat = t2.text_input("Chat ID", type="password", placeholder="оставьте пустым, чтобы не менять")
        tg_enabled = st.checkbox("Отправлять новые подходящие вакансии в Telegram при автозапуске", bool(c["telegram_enabled"]))
        if st.form_submit_button("💾 Сохранить Telegram", type="primary"):
            upd: Dict[str, Any] = {}
            if tg_token.strip():
                upd["TELEGRAM_BOT_TOKEN"] = tg_token.strip()
            if tg_chat.strip():
                upd["TELEGRAM_CHAT_ID"] = tg_chat.strip()
            if upd:
                env_store.update_env(upd)
            c = load_config()
            c["telegram_enabled"] = bool(tg_enabled)
            save_config(c)
            ss.tg_check = None
            flash("success", "✅ Настройки Telegram сохранены")
            st.rerun()
    g1, g2 = st.columns(2)
    if g1.button("📨 Тест Telegram", **STRETCH):
        try:
            from telegram_notifier import TelegramNotifier
            ss.tg_check = ("ok", TelegramNotifier(verify_ssl=c.get("ai_ssl_verify", True)).test())
        except Exception as e:
            ss.tg_check = ("error", str(e))
    if g2.button("🗑️ Удалить данные Telegram", **STRETCH):
        env_store.update_env({"TELEGRAM_BOT_TOKEN": None, "TELEGRAM_CHAT_ID": None})
        flash("success", "Данные Telegram удалены из .env")
        st.rerun()
    if ss.tg_check:
        (st.success if ss.tg_check[0] == "ok" else st.error)(ss.tg_check[1])

    with st.expander("HH.ru: токен приложения и вход для откликов (необязательно)"):
        st.caption("С токеном приложения (dev.hh.ru) поиск HH идёт через официальный API. "
                   "Для откликов из интерфейса один раз выполните login_hh.py, войдите в HH и закройте окно браузера.")
        with st.form("hh_token_form", clear_on_submit=True):
            hh_tok = st.text_input("HH_ACCESS_TOKEN", type="password", placeholder="оставьте пустым, чтобы не менять")
            if st.form_submit_button("💾 Сохранить токен HH"):
                if hh_tok.strip():
                    env_store.update_env({"HH_ACCESS_TOKEN": hh_tok.strip()})
                flash("success", "✅ Токен HH сохранён")
                st.rerun()

    st.divider()
    st.subheader("⏰ Ежедневный автозапуск (Планировщик Windows)")
    import scheduler_manager as sm
    c = load_config()
    s1, s2 = st.columns(2)
    sched_on = s1.toggle("Запускать поиск раз в день", bool(c["scheduler_enabled"]), key="sched_on")
    sched_time = s2.time_input("Время", dtime.fromisoformat(c["scheduler_time"]), key="sched_time", step=300)
    if st.button("💾 Сохранить автозапуск", key="sched_save"):
        c = load_config()
        c["scheduler_enabled"] = bool(sched_on)
        c["scheduler_time"] = sched_time.strftime("%H:%M")
        save_config(c)
        msg = "Настройки автозапуска сохранены"
        ok = True
        if sm.is_windows():
            res = sm.sync_with_config(c["scheduler_enabled"], c["scheduler_time"])
            msg += " · " + res["message"]
            ok = res["ok"]
        else:
            msg += " · Планировщик заданий доступен только в Windows (на Linux используйте cron: python run_scheduled.py)"
        flash("success" if ok else "error", msg)
        st.rerun()
