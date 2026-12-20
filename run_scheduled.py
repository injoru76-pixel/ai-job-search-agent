# run_scheduled.py
"""
Запуск без интерфейса (для Планировщика Windows или вручную):
    venv\\Scripts\\python run_scheduled.py [--no-ai] [--no-telegram]

Берёт настройки из config.json и ключи из .env, ищет вакансии, оценивает AI,
сохраняет в SQLite + reports/ и отправляет в Telegram ТОЛЬКО новые вакансии выше порога.
"""
import argparse
import sys
import traceback
from datetime import datetime

from config_manager import ensure_dirs, load_config, load_env, setup_console_utf8


def log(msg: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def main(argv=None) -> int:
    setup_console_utf8()
    parser = argparse.ArgumentParser(description="AI Job Agent — запуск по расписанию")
    parser.add_argument("--no-ai", action="store_true", help="без AI-оценки")
    parser.add_argument("--no-telegram", action="store_true", help="не отправлять в Telegram")
    args = parser.parse_args(argv)

    load_env()
    ensure_dirs()
    cfg = load_config()
    log("🚀 Старт планового поиска")

    from ai_client import AIError, build_client_from_config
    from main_agent import JobSearchAgent
    from resume_parser import ResumeError

    ai = None
    if not args.no_ai:
        ai = build_client_from_config(cfg, log=log)
        if not ai.has_key:
            log(f"⚠️ Нет API-ключа для {ai.provider} — оцениваю только по ключевым словам")
            ai = None
        else:
            log(f"🤖 AI: {ai.provider}, модель {ai.model} (ключ из {ai.key_source})")
    try:
        agent = JobSearchAgent(cfg, ai_client=ai, log=log)
    except ResumeError as e:
        log(f"❌ {e}")
        return 2
    result = agent.run(use_ai=ai is not None)
    st = result["ai_stats"]
    log(f"📊 Уникальных: {len(result['jobs'])}, новых: {result['new_count']}, "
        f"подходящих (≥{cfg['min_match_score']}%): {result['matched_count']}")
    if ai is not None:
        log(f"🤖 AI: оценено {st.get('scored_ok')}, ошибок оценки {st.get('scored_failed')}, "
            f"сбоев запросов {st.get('error_count')}" + (f", последний: {st.get('last_error')}" if st.get('last_error') else ""))
    for name, path in result["reports"].items():
        log(f"💾 {name}: {path}")

    if cfg.get("telegram_enabled") and not args.no_telegram:
        from telegram_notifier import TelegramError, TelegramNotifier
        notifier = TelegramNotifier(verify_ssl=cfg.get("ai_ssl_verify", True))
        if not notifier.configured:
            log("⚠️ Telegram включён, но в .env нет TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")
        else:
            fresh = [j for j in result["jobs"] if j.get("is_new")
                     and j.get("combined_score", 0) >= cfg["min_match_score"]
                     and not agent.db.is_notified(j["url_norm"])]
            try:
                if fresh:
                    n = notifier.send_jobs(fresh[:50])
                    agent.db.mark_notified([j["url_norm"] for j in fresh[:50]])
                    log(f"📨 Telegram: отправлено {len(fresh[:50])} вакансий ({n} сообщ.)")
                else:
                    log("📭 Новых подходящих вакансий нет — в Telegram ничего не отправляю")
            except TelegramError as e:
                log(f"❌ Telegram: {e}")
    log(f"🏁 Готово за {result['duration_min']} мин")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("❌ Критическая ошибка:\n" + traceback.format_exc())
        sys.exit(1)
