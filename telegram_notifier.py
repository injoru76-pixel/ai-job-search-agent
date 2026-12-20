# telegram_notifier.py
"""
Уведомления в Telegram через Bot API (без сторонних библиотек).
TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID берутся из .env (или передаются из интерфейса).
"""
import html
import os
from typing import Any, Dict, List, Optional

import requests

MAX_LEN = 4096
SAFE_LEN = 3900


class TelegramError(Exception):
    pass


def escape(text: Any) -> str:
    return html.escape(str(text or ""), quote=False)


def chunk_blocks(blocks: List[str], limit: int = SAFE_LEN) -> List[str]:
    """Склеивает готовые HTML-блоки в сообщения ≤ limit, не разрывая теги внутри блока."""
    chunks, current = [], ""
    for block in blocks:
        if len(block) > limit:  # один огромный блок — режем по строкам
            lines, piece = block.split("\n"), ""
            for line in lines:
                line = line[:limit]
                if len(piece) + len(line) + 1 > limit:
                    chunks.append(piece)
                    piece = ""
                piece += line + "\n"
            block = piece.rstrip("\n")
        if current and len(current) + len(block) + 2 > limit:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{block}" if current else block
    if current:
        chunks.append(current)
    return [c[:MAX_LEN] for c in chunks if c.strip()]


def format_job_block(i: int, job: Dict[str, Any]) -> str:
    score = job.get("combined_score")
    parts = [f"<b>{i}. {escape(job.get('title'))}</b>"]
    meta = []
    if job.get("company"):
        meta.append(f"🏢 {escape(job.get('company'))}")
    if job.get("salary"):
        meta.append(f"💰 {escape(job.get('salary'))}")
    if score is not None:
        meta.append(f"🎯 {float(score):.0f}%")
    meta.append(f"📍 {escape(job.get('source'))}")
    parts.append(" · ".join(meta))
    if job.get("ai_reason"):
        parts.append(f"<i>{escape(str(job['ai_reason'])[:400])}</i>")
    if job.get("url"):
        parts.append(f'<a href="{html.escape(str(job["url"]), quote=True)}">Открыть вакансию</a>')
    return "\n".join(parts)


class TelegramNotifier:
    def __init__(self, token: Optional[str] = None, chat_id: Optional[str] = None, verify_ssl: bool = True,
                 timeout: int = 20):
        self.token = (token or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        self.chat_id = str(chat_id or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        self.verify_ssl = verify_ssl
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def _post(self, method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self.configured:
            raise TelegramError("Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID (.env или боковая панель)")
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        try:
            r = requests.post(url, json=payload, timeout=self.timeout, verify=self.verify_ssl)
        except requests.RequestException as e:
            # не показываем токен в тексте ошибки
            raise TelegramError(f"Сеть недоступна: {type(e).__name__}") from None
        try:
            data = r.json()
        except ValueError:
            raise TelegramError(f"Telegram ответил HTTP {r.status_code}") from None
        if not data.get("ok"):
            raise TelegramError(f"Telegram: {data.get('description', 'ошибка')} (код {data.get('error_code')})")
        return data

    def send_message(self, text: str, parse_mode: str = "HTML") -> int:
        """Отправляет текст (при необходимости — несколькими сообщениями). Возвращает число сообщений."""
        parts = chunk_blocks(text.split("\n\n")) if len(text) > SAFE_LEN else [text]
        for part in parts:
            self._post("sendMessage", {"chat_id": self.chat_id, "text": part, "parse_mode": parse_mode,
                                       "disable_web_page_preview": True})
        return len(parts)

    send_report = send_message  # совместимость со старым кодом

    def send_jobs(self, jobs: List[Dict[str, Any]], title: str = "🆕 Новые подходящие вакансии") -> int:
        if not jobs:
            return 0
        header = f"<b>{escape(title)}</b> — {len(jobs)} шт."
        blocks = [header] + [format_job_block(i, j) for i, j in enumerate(jobs, 1)]
        count = 0
        for part in chunk_blocks(blocks):
            self._post("sendMessage", {"chat_id": self.chat_id, "text": part, "parse_mode": "HTML",
                                       "disable_web_page_preview": True})
            count += 1
        return count

    def test(self) -> str:
        me = self._post("getMe", {})
        name = me.get("result", {}).get("username", "?")
        self.send_message(f"✅ <b>AI Job Agent</b>: тестовое сообщение от бота @{escape(name)}. Уведомления работают!")
        return f"Сообщение отправлено ботом @{name}"
