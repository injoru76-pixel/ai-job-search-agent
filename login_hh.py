r"""
Разовый вход в HH.ru с сохранением сессии в папку hh_session.

Запуск:  venv\Scripts\python login_hh.py
Откроется окно браузера → войдите в свой аккаунт HH → закройте окно.
Сессия сохранится и будет использоваться для откликов из веб-интерфейса.
"""
from config_manager import setup_console_utf8
from hh_parser_sync import open_login_browser

if __name__ == "__main__":
    setup_console_utf8()
    print("Открываю браузер для входа в HH.ru…")
    result = open_login_browser(timeout_minutes=10)
    print(result.get("message", result))
    input("Нажмите Enter, чтобы закрыть это окно…")
