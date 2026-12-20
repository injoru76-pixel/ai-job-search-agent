# env_store.py
"""
Чтение и запись локального файла .env из веб-интерфейса.

* .env хранится только на компьютере пользователя и исключён из git.
* Значения ключей никогда не возвращаются в интерфейс в открытом виде — только статус и маска.
"""
import os
import re
from typing import Dict, Iterable, Optional

from config_manager import ENV_PATH

SECRET_VARS = [
    "XAI_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "HH_ACCESS_TOKEN",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
]
PLAIN_VARS = ["AI_PROVIDER", "OPENAI_BASE_URL", "AI_MODEL"]
ALL_VARS = PLAIN_VARS + SECRET_VARS

PROVIDER_ENV = {
    "Grok (xAI)": "XAI_API_KEY",
    "Google Gemini": "GEMINI_API_KEY",
    "OpenAI / Compatible": "OPENAI_API_KEY",
}


def read_env(path: str = ENV_PATH) -> Dict[str, str]:
    data: Dict[str, str] = {}
    if not os.path.exists(path):
        return data
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip().replace("export ", "")
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                data[k] = v
    except OSError:
        pass
    return data


def _quote(v: str) -> str:
    v = str(v).replace("\r", "").replace("\n", "")
    if re.search(r"[\s#\"']", v):
        return '"' + v.replace('"', "") + '"'
    return v


def update_env(updates: Dict[str, Optional[str]], path: str = ENV_PATH, apply_to_environ: bool = True) -> Dict[str, str]:
    """
    Обновляет переменные в .env, сохраняя остальные строки и комментарии.
    Значение None или "" удаляет переменную. Возвращает итоговое содержимое (для внутреннего использования).
    """
    lines = []
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    remaining = dict(updates)
    out = []
    for line in lines:
        m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if m and m.group(1) in remaining:
            key = m.group(1)
            val = remaining.pop(key)
            if val is None or str(val).strip() == "":
                continue  # удаляем строку
            out.append(f"{key}={_quote(str(val).strip())}")
        else:
            out.append(line)
    for key, val in remaining.items():
        if val is not None and str(val).strip() != "":
            out.append(f"{key}={_quote(str(val).strip())}")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(out).rstrip("\n") + "\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    data = read_env(path)
    if apply_to_environ:
        for key in updates:
            if key in data and data[key]:
                os.environ[key] = data[key]
            else:
                os.environ.pop(key, None)
    return data


def get_value(name: str, path: str = ENV_PATH) -> str:
    v = (os.environ.get(name) or "").strip()
    if v:
        return v
    return (read_env(path).get(name) or "").strip()


def is_configured(name: str, path: str = ENV_PATH) -> bool:
    return bool(get_value(name, path))


def mask(value: str) -> str:
    """'abcd1234wxyz' → '••••wxyz'. Никогда не показывает начало ключа."""
    value = str(value or "")
    if not value:
        return ""
    return "••••" + value[-4:] if len(value) > 8 else "••••"


def status(names: Iterable[str] = SECRET_VARS, path: str = ENV_PATH) -> Dict[str, Dict[str, object]]:
    return {n: {"configured": is_configured(n, path), "masked": mask(get_value(n, path))} for n in names}
