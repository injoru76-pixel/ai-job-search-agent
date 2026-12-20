# scheduler_manager.py
"""
Ежедневный автозапуск через Планировщик заданий Windows (schtasks).
Задача JobAgentDailySearch запускает run_scheduled.bat в указанное время.
Задача выполняется, когда вы вошли в Windows (компьютер должен быть включён).
"""
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from typing import Any, Dict, List

from config_manager import BASE_DIR

TASK_NAME = "JobAgentDailySearch"
RUNNER_BAT = os.path.join(BASE_DIR, "run_scheduled.bat")


def is_windows() -> bool:
    return os.name == "nt"


def _decode(raw: bytes) -> str:
    if not raw:
        return ""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    for enc in ("utf-8", "oem" if is_windows() else "cp866", "cp1251"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _run(args: List[str], timeout: int = 30) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    if is_windows():
        kwargs["creationflags"] = 0x08000000  # без всплывающего окна консоли
    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout, **kwargs)
    except FileNotFoundError:
        return {"code": -1, "out": "", "err": "schtasks не найден (это не Windows?)"}
    except subprocess.TimeoutExpired:
        return {"code": -1, "out": "", "err": "schtasks не ответил вовремя"}
    return {"code": proc.returncode, "out": _decode(proc.stdout), "err": _decode(proc.stderr)}


def _validate_time(time_str: str) -> str:
    m = re.match(r"^\s*(\d{1,2}):(\d{2})", str(time_str or ""))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError(f"Неверное время: {time_str!r} (нужно ЧЧ:ММ)")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def create_task(time_str: str, task_name: str = TASK_NAME) -> Dict[str, Any]:
    if not is_windows():
        return {"ok": False, "message": "Автозапуск через Планировщик доступен только в Windows"}
    t = _validate_time(time_str)
    if not os.path.exists(RUNNER_BAT):
        return {"ok": False, "message": f"Не найден {RUNNER_BAT}"}
    res = _run(["schtasks", "/Create", "/TN", task_name, "/TR", f'"{RUNNER_BAT}"',
                "/SC", "DAILY", "/ST", t, "/F"])
    if res["code"] == 0:
        return {"ok": True, "message": f"✅ Автозапуск включён: ежедневно в {t}"}
    return {"ok": False, "message": f"Не удалось создать задачу: {(res['err'] or res['out']).strip()}"}


def delete_task(task_name: str = TASK_NAME) -> Dict[str, Any]:
    if not is_windows():
        return {"ok": False, "message": "Только Windows"}
    if not query_task(task_name).get("exists"):
        return {"ok": True, "message": "Автозапуск выключен (задачи нет)"}
    res = _run(["schtasks", "/Delete", "/TN", task_name, "/F"])
    if res["code"] == 0:
        return {"ok": True, "message": "⏹ Автозапуск выключен (задача удалена)"}
    return {"ok": False, "message": f"Не удалось удалить задачу: {(res['err'] or res['out']).strip()}"}


def query_task(task_name: str = TASK_NAME) -> Dict[str, Any]:
    """{'exists': bool, 'time': 'ЧЧ:ММ' | None, 'enabled': bool | None, 'command': str, ...}"""
    if not is_windows():
        return {"exists": False, "supported": False}
    res = _run(["schtasks", "/Query", "/TN", task_name, "/XML"])
    if res["code"] != 0:
        return {"exists": False, "supported": True}
    info: Dict[str, Any] = {"exists": True, "supported": True, "time": None, "enabled": None, "command": ""}
    xml_text = re.sub(r"^\s*<\?xml[^>]*\?>", "", res["out"].lstrip("\ufeff")).strip()
    try:
        root = ET.fromstring(xml_text)
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        sb = root.find(".//t:CalendarTrigger/t:StartBoundary", ns)
        if sb is not None and sb.text and "T" in sb.text:
            info["time"] = sb.text.split("T")[1][:5]
        en = root.find(".//t:Settings/t:Enabled", ns)
        info["enabled"] = (en is None) or (en.text or "").strip().lower() == "true"
        cmd = root.find(".//t:Exec/t:Command", ns)
        info["command"] = (cmd.text or "").strip() if cmd is not None else ""
    except ET.ParseError:
        pass
    # последний запуск/результат — через PowerShell (необязательно)
    ps = _run(["powershell", "-NoProfile", "-Command",
               f"$i = Get-ScheduledTaskInfo -TaskName '{task_name}' -ErrorAction SilentlyContinue; "
               "if ($i) { '{0}|{1}|{2}' -f $i.LastRunTime.ToString('yyyy-MM-dd HH:mm'), $i.LastTaskResult, "
               "$i.NextRunTime.ToString('yyyy-MM-dd HH:mm') }"], timeout=30)
    parts = ps["out"].strip().split("|")
    if ps["code"] == 0 and len(parts) == 3:
        info["last_run"], info["last_result"], info["next_run"] = parts
    return info


def sync_with_config(enabled: bool, time_str: str) -> Dict[str, Any]:
    """Приводит Планировщик в соответствие с настройками (включить/обновить время/выключить)."""
    if not is_windows():
        return {"ok": False, "message": "Автозапуск через Планировщик доступен только в Windows"}
    if enabled:
        return create_task(time_str)
    return delete_task()
