# ai_client.py
"""
Универсальный AI-клиент: Grok (xAI), Google Gemini и любой OpenAI-совместимый API
(OpenAI, OpenRouter, DeepSeek, LM Studio и т.п.).

Главные принципы:
* при ЛЮБОЙ ошибке пробуем запасные модели, а не тихо возвращаем 0;
* все сбои считаются (error_count) и запоминаются (last_error, errors) — интерфейс их показывает;
* 429/5xx/таймауты — повтор с экспоненциальной паузой; 401/403 (неверный ключ) — сразу понятная ошибка.
"""
import json
import os
import re
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

AUTO = "auto"
GROK = "Grok (xAI)"
GEMINI = "Google Gemini"
OPENAI = "OpenAI / Compatible"

PROVIDERS: Dict[str, Dict[str, Any]] = {
    GROK: {
        "kind": "openai",
        "base_url": "https://api.x.ai/v1",
        "env": ["XAI_API_KEY", "GROK_API_KEY"],
        # Проверено по docs.x.ai (декабрь 2026): grok-4.20-non-reasoning — быстрый и дешёвый,
        # grok-4.3 / grok-4.7 — запасные.
        "default_model": "grok-4.20-non-reasoning",
        "fallbacks": ["grok-4.3", "grok-4.7"],
        "key_url": "https://console.x.ai",
    },
    GEMINI: {
        "kind": "gemini",
        "env": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        # gemini-2.0-flash отключена; gemini-2.5-flash с 01.12.2026 перенаправляется на 3.5-flash-lite.
        "default_model": "gemini-3.8-flash",
        "fallbacks": ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-2.5-flash-lite"],
        "key_url": "https://aistudio.google.com/apikey",
    },
    OPENAI: {
        "kind": "openai",
        "base_url": "https://api.openai.com/v1",
        "env": ["OPENAI_API_KEY"],
        "default_model": "gpt-6-luna",
        "fallbacks": ["gpt-6.1-terra"],
        "key_url": "https://platform.openai.com/api-keys",
    },
}
PROVIDER_NAMES = [GROK, GEMINI, OPENAI]
AUTO_ORDER = [GROK, GEMINI, OPENAI]


class AIError(Exception):
    """Понятная ошибка AI для показа в интерфейсе."""


def get_env_key(provider: str) -> (Optional[str], Optional[str]):
    """Возвращает (ключ, имя переменной) из окружения/.env или (None, None)."""
    info = PROVIDERS.get(provider)
    if not info:
        return None, None
    for name in info["env"]:
        value = (os.getenv(name) or "").strip()
        if value:
            return value, name
    return None, None


def resolve_provider(provider: str) -> str:
    """'auto' → первый провайдер, для которого есть ключ (Grok → Gemini → OpenAI)."""
    if provider in PROVIDERS:
        return provider
    for name in AUTO_ORDER:
        if get_env_key(name)[0]:
            return name
    return GROK


def parse_model_list(text: str) -> List[str]:
    return [m.strip() for m in re.split(r"[,;\n]", text or "") if m.strip()]


# ---------------------------------------------------------------- JSON utils
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)


def extract_json(text: str) -> Any:
    """
    Достаёт JSON из ответа модели: понимает ```json ...```, текст вокруг,
    а при обрезанном ответе собирает все целые объекты {...} поштучно.
    Возвращает dict/list или None.
    """
    if text is None:
        return None
    text = str(text).strip()
    if not text:
        return None
    candidates = [text]
    candidates += [m.strip() for m in _FENCE_RE.findall(text)]
    if text.startswith("```"):  # незакрытый блок кода
        candidates.append(re.sub(r"^```(?:json|JSON)?", "", text).strip("`").strip())
    decoder = json.JSONDecoder()
    for cand in candidates:
        try:
            return json.loads(cand)
        except Exception:
            pass
        # текст до/после JSON: декодируем с первой скобки
        positions = [p for p in (cand.find("{"), cand.find("[")) if p >= 0]
        if positions:
            try:
                obj, _ = decoder.raw_decode(cand[min(positions):])
                return obj
            except Exception:
                pass
    # Ответ обрезан или «грязный»: собираем отдельные полные плоские объекты {...}.
    objects = []
    for m in re.finditer(r"\{[^{}]*\}", text):
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                objects.append(obj)
        except Exception:
            continue
    return objects or None


def _short(err: Exception, limit: int = 300) -> str:
    msg = f"{type(err).__name__}: {err}"
    msg = re.sub(r"\s+", " ", msg)
    return msg[:limit]


def _status_code(err: Exception) -> Optional[int]:
    for attr in ("status_code", "code", "status"):
        val = getattr(err, attr, None)
        if isinstance(val, int):
            return val
    resp = getattr(err, "response", None)
    val = getattr(resp, "status_code", None)
    if isinstance(val, int):
        return val
    m = re.search(r"\b(400|401|403|404|408|409|429|500|502|503|504)\b", str(err))
    return int(m.group(1)) if m else None


def _is_auth_error(err: Exception) -> bool:
    code = _status_code(err)
    text = str(err).lower()
    if code == 401:
        return True
    return any(s in text for s in ("invalid api key", "incorrect api key", "api key not valid",
                                   "api_key_invalid", "invalid x-api-key", "no api key"))


def _is_retryable(err: Exception) -> bool:
    code = _status_code(err)
    if code in (408, 409, 429, 500, 502, 503, 504):
        return True
    name = type(err).__name__.lower()
    text = str(err).lower()
    return ("timeout" in name or "timeout" in text or "connection" in name
            or "temporarily" in text or "overloaded" in text or "unavailable" in text
            or "resource_exhausted" in text or "rate limit" in text)


# ---------------------------------------------------------------- client
class AIClient:
    def __init__(self, provider: str = AUTO, api_key: Optional[str] = None, model: Optional[str] = None,
                 fallback_models: Optional[List[str]] = None, base_url: Optional[str] = None,
                 timeout: float = 120.0, verify_ssl: bool = True, max_retries: int = 3,
                 log: Callable[[str], None] = print):
        self.provider = resolve_provider(provider)
        self.info = PROVIDERS[self.provider]
        self.kind = self.info["kind"]
        env_key, env_name = get_env_key(self.provider)
        self.api_key = (api_key or "").strip() or env_key
        self.key_source = "интерфейс" if (api_key or "").strip() else (f".env ({env_name})" if env_key else None)
        self.model = (model or "").strip() or self.info["default_model"]
        fb = fallback_models if fallback_models else list(self.info["fallbacks"])
        self.models = [self.model] + [m for m in fb if m and m != self.model]
        self.base_url = (base_url or "").strip() or self.info.get("base_url")
        self.timeout = timeout
        self.verify_ssl = verify_ssl
        self.max_retries = max_retries
        self.log = log or (lambda *_: None)
        self._client = None
        self._lock = threading.Lock()
        # статистика
        self.calls_ok = 0
        self.error_count = 0
        self.last_error: Optional[str] = None
        self.errors: List[str] = []
        self.last_model_used: Optional[str] = None
        self.dead_models: set = set()

    # ------------------------------------------------------------ helpers
    @property
    def has_key(self) -> bool:
        return bool(self.api_key)

    def _record_error(self, text: str) -> None:
        with self._lock:
            self.error_count += 1
            self.last_error = text
            self.errors.append(f"{datetime.now():%H:%M:%S} {text}")
            self.errors = self.errors[-30:]

    def stats(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "models_chain": list(self.models),
            "last_model_used": self.last_model_used,
            "calls_ok": self.calls_ok,
            "error_count": self.error_count,
            "last_error": self.last_error,
            "errors": list(self.errors),
            "key_source": self.key_source,
        }

    def _get_client(self):
        if self._client is not None:
            return self._client
        if not self.api_key:
            raise AIError(f"Нет API-ключа для «{self.provider}». Добавьте {self.info['env'][0]}=... в .env "
                          f"или введите ключ в боковой панели. Получить ключ: {self.info['key_url']}")
        if self.kind == "openai":
            try:
                import httpx
                from openai import OpenAI
            except ImportError as e:
                raise AIError("Не установлена библиотека openai: pip install openai") from e
            self._client = OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=self.timeout,
                max_retries=0,  # повторы делаем сами, чтобы считать ошибки
                http_client=httpx.Client(verify=self.verify_ssl, timeout=self.timeout),
            )
        else:
            try:
                from google import genai
                from google.genai import types
            except ImportError as e:
                raise AIError("Не установлена библиотека google-genai: pip install google-genai") from e
            http_kwargs: Dict[str, Any] = {"timeout": int(self.timeout * 1000)}
            if self.base_url:  # обычно не нужен; используется в тестах/прокси
                http_kwargs["base_url"] = self.base_url
            self._client = genai.Client(api_key=self.api_key, http_options=types.HttpOptions(**http_kwargs))
        return self._client

    # ------------------------------------------------------------ low level calls
    def _call_openai(self, model: str, system: str, user: str, json_mode: bool, temperature: Optional[float]) -> str:
        client = self._get_client()
        kwargs: Dict[str, Any] = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        for _ in range(3):
            try:
                resp = client.chat.completions.create(**kwargs)
                break
            except Exception as e:
                text = str(e).lower()
                code = _status_code(e)
                # Некоторые модели/серверы не понимают temperature или response_format — убираем и пробуем снова.
                if code == 400 and "temperature" in text and "temperature" in kwargs:
                    kwargs.pop("temperature")
                    continue
                if code == 400 and "response_format" in kwargs and ("response_format" in text or "json" in text):
                    kwargs.pop("response_format")
                    continue
                raise
        else:
            raise AIError("Не удалось подобрать параметры запроса")
        if not getattr(resp, "choices", None):
            raise AIError("Пустой ответ модели (нет choices)")
        content = resp.choices[0].message.content
        if isinstance(content, list):  # редкие серверы возвращают список частей
            content = "".join(str(getattr(p, "text", p)) for p in content)
        if not content or not str(content).strip():
            raise AIError("Пустой ответ модели")
        return str(content)

    def _call_gemini(self, model: str, system: str, user: str, json_mode: bool, temperature: Optional[float]) -> str:
        from google.genai import types
        client = self._get_client()
        cfg: Dict[str, Any] = {"system_instruction": system}
        if temperature is not None:
            cfg["temperature"] = temperature
        if json_mode:
            cfg["response_mime_type"] = "application/json"
        resp = client.models.generate_content(model=model, contents=user,
                                              config=types.GenerateContentConfig(**cfg))
        text = getattr(resp, "text", None)
        if not text or not str(text).strip():
            reason = ""
            try:
                reason = str(resp.candidates[0].finish_reason)
            except Exception:
                pass
            raise AIError(f"Пустой ответ Gemini {reason}".strip())
        return str(text)

    # ------------------------------------------------------------ public API
    def chat(self, system: str, user: str, json_mode: bool = False, temperature: Optional[float] = 0.2) -> str:
        """Отправляет запрос; при любой ошибке пробует следующую модель. Бросает AIError, если не вышло."""
        last_exc: Optional[Exception] = None
        models = [m for m in self.models if m not in self.dead_models] or list(self.models)
        for model in models:
            for attempt in range(self.max_retries):
                try:
                    if self.kind == "openai":
                        text = self._call_openai(model, system, user, json_mode, temperature)
                    else:
                        text = self._call_gemini(model, system, user, json_mode, temperature)
                    with self._lock:
                        self.calls_ok += 1
                        self.last_model_used = model
                    return text
                except AIError as e:
                    last_exc = e
                    self._record_error(f"[{model}] {e}")
                    if "Нет API-ключа" in str(e):
                        raise
                    break  # пустой ответ → следующая модель
                except Exception as e:
                    last_exc = e
                    self._record_error(f"[{model}] {_short(e)}")
                    if _is_auth_error(e):
                        raise AIError(f"Ключ отклонён провайдером {self.provider} ({self.key_source}): {_short(e, 200)}") from e
                    code = _status_code(e)
                    if code in (400, 404) and not _is_retryable(e):
                        # модель не существует/не поддерживается — больше её не трогаем в этом запуске
                        self.dead_models.add(model)
                        break
                    if _is_retryable(e) and attempt < self.max_retries - 1:
                        wait = min(60.0, 2.0 * (2 ** attempt)) if code == 429 else 1.5 * (attempt + 1)
                        self.log(f"⏳ {model}: {_short(e, 120)} — повтор через {wait:.0f} с")
                        time.sleep(wait)
                        continue
                    break
            self.log(f"↪️ Переключаюсь с модели {model} на запасную")
        raise AIError(f"Все модели недоступны ({', '.join(models)}). Последняя ошибка: "
                      f"{_short(last_exc) if last_exc else 'нет'}")

    def chat_json(self, system: str, user: str, temperature: Optional[float] = 0.1) -> Any:
        text = self.chat(system, user, json_mode=True, temperature=temperature)
        data = extract_json(text)
        if data is None:
            raise AIError(f"Модель вернула не JSON: {text[:200]}")
        return data

    def test_connection(self) -> str:
        text = self.chat("Ты тестовый помощник.", "Ответь одним словом: OK", json_mode=False, temperature=0)
        return f"{self.provider} · {self.last_model_used}: {text.strip()[:50]}"

    def list_models(self) -> List[str]:
        client = self._get_client()
        names: List[str] = []
        if self.kind == "openai":
            for m in client.models.list():
                names.append(getattr(m, "id", str(m)))
        else:
            for m in client.models.list():
                actions = getattr(m, "supported_actions", None) or []
                name = (getattr(m, "name", "") or "").replace("models/", "")
                if not actions or "generateContent" in actions:
                    names.append(name)
        return sorted(set(n for n in names if n))

    def generate_cover_letter(self, resume_profile: str, job: Dict[str, Any], candidate_name: str = "",
                              extra_wishes: str = "") -> str:
        """Короткое сопроводительное письмо на русском под конкретную вакансию."""
        description = re.sub(r"\s+", " ", str(job.get("description") or ""))[:4000]
        system = ("Ты опытный карьерный консультант. Пишешь живые, конкретные "
                  "сопроводительные письма на русском языке без канцелярита и без выдуманных фактов.")
        user = f"""Напиши сопроводительное письмо (120–180 слов) от лица кандидата.

ПРОФИЛЬ КАНДИДАТА:
{resume_profile}

ВАКАНСИЯ: {job.get('title', '')}
КОМПАНИЯ: {job.get('company', '')}
ОПИСАНИЕ: {description or 'нет описания — опирайся на название вакансии'}

Требования:
- обращение «Здравствуйте!»;
- 2–3 самых релевантных достижения/опыта кандидата именно под эту вакансию, с цифрами из профиля;
- не выдумывай фактов, которых нет в профиле;
- завершение с готовностью обсудить детали; если известно имя кандидата, подпиши письмо им: {candidate_name or "(имя не указано — без подписи)"};
- без markdown, только обычный текст.
{('Дополнительно: ' + extra_wishes) if extra_wishes else ''}"""
        text = self.chat(system, user, json_mode=False, temperature=0.6)
        return text.strip().strip("`").strip()


def build_client_from_config(cfg: Dict[str, Any], api_key: Optional[str] = None,
                             log: Callable[[str], None] = print) -> AIClient:
    provider = resolve_provider(cfg.get("ai_provider", AUTO))
    fallbacks = parse_model_list(cfg.get("ai_fallback_models", "")) or None
    base_url = cfg.get("openai_base_url") if provider == OPENAI else None
    return AIClient(provider=provider, api_key=api_key, model=cfg.get("ai_model") or None,
                    fallback_models=fallbacks, base_url=base_url,
                    verify_ssl=bool(cfg.get("ai_ssl_verify", True)), log=log)
