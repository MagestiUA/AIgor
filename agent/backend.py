"""Вибір і перевірка LLM-бекенда за налаштуваннями користувача.

Пріоритет: налаштування застосунку (settings.json, UI «Налаштування») > .env/env >
дефолти config.py. Це потрібно для збірки для інших розробників: у них немає нашого
.env — адресу сервера, порт і власний ключ вони задають у вікні налаштувань.

Ключі settings.json: llm_backend ("" | "strata" | "ollama" | "openai"), llm_host, llm_port,
llm_api_key, llm_model ("" = взяти першу модель із /v1/models).
"""
from __future__ import annotations

import re

import requests

from . import config
from . import settings as S


def build_base_url(host: str, port: str | int = "") -> str:
    """'62.1.2.3' + 8000 -> 'http://62.1.2.3:8000/v1'. Терпимо до схеми, порту в
    самому host, зайвих слешів і готового суфікса /v1."""
    h = (host or "").strip().rstrip("/")
    if not h:
        return ""
    if not re.match(r"^https?://", h, re.I):
        h = "http://" + h
    h = re.sub(r"/v1$", "", h, flags=re.I)
    p = str(port or "").strip()
    if p and not re.search(r":\d+$", h):
        h = f"{h}:{p}"
    return h + "/v1"


def resolve(settings: dict | None = None) -> dict:
    """Ефективна конфігурація: {backend, base_url, model, api_key}."""
    s = settings if settings is not None else S.load()
    backend = (s.get("llm_backend") or config.BACKEND or "strata").lower()
    if backend == "strata":     # локальна Qwen4 у Strata: адреса й модель фіксовані (поля сервера/моделі — для інших бекендів)
        return {"backend": "strata", "base_url": config.STRATA_URL, "model": config.STRATA_MODEL, "api_key": "local"}
    base_url = build_base_url(s.get("llm_host", ""), s.get("llm_port", "")) or config.REMOTE_BASE_URL
    return {
        "backend": backend,
        "base_url": base_url,
        "model": s.get("llm_model") or (config.REMOTE_MODEL if backend == "openai" else config.LOCAL_MODEL),
        "api_key": s.get("llm_api_key") or "",       # порожній -> клієнт візьме з env
    }


def make_client(settings: dict | None = None):
    cfg = resolve(settings)
    if cfg["backend"] == "strata":
        from .llm_openai import OpenAIClient
        # локальний сервер не «прокидається» хвилинами, як орендований: недоступний → швидко кажемо, що його запустити
        c = OpenAIClient(base_url=cfg["base_url"], model=cfg["model"], api_key=cfg["api_key"], flavor="strata",
                         wake_timeout=20.0, retry_delay=4.0)
        from . import strata
        c.autostart = lambda: strata.ensure_running(cfg["base_url"])     # налаштування читає свіжі (тека могла змінитись)
        return c
    if cfg["backend"] == "openai":
        from .llm_openai import OpenAIClient
        return OpenAIClient(base_url=cfg["base_url"], model=cfg["model"], api_key=cfg["api_key"])
    from .llm import OllamaClient
    # локально: одна модель на всі ролі, вікно з limits (як на сервері)
    return OllamaClient(model=(settings if settings is not None else S.load()).get("llm_model") or config.LOCAL_MODEL)


def test_connection(base_url: str, api_key: str = "", timeout: float = 15.0) -> tuple[bool, str, list[str]]:
    """Перевірка сервера: GET /models. Повертає (ok, повідомлення, список моделей).
    Ключ береться з аргумента, а якщо порожній — з env (LLM_API_KEY / .env)."""
    import os
    key = api_key or os.environ.get(config.REMOTE_KEY_ENV, "")
    if not base_url:
        return False, "Не вказано адресу сервера.", []
    if not key:
        return False, "Не вказано API-ключ.", []
    try:
        r = requests.get(base_url.rstrip("/") + "/models",
                         headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
    except requests.exceptions.ConnectTimeout:
        return False, "Сервер не відповів вчасно (можливо, у гібернації або IP не в фаєрволі).", []
    except requests.exceptions.ConnectionError:
        return False, "Не вдалося підключитися (перевірте адресу/порт, VPN/фаєрвол).", []
    except requests.exceptions.RequestException as e:
        return False, f"Помилка запиту: {e}", []
    if r.status_code in (401, 403):
        return False, "Сервер відхилив ключ (401/403) — перевірте API-ключ.", []
    if not r.ok:
        return False, f"Сервер відповів HTTP {r.status_code}.", []
    try:
        models = [m["id"] for m in r.json().get("data", [])]
    except Exception:
        return False, "Відповідь сервера — не OpenAI-сумісний /models.", []
    return True, f"З'єднання OK. Моделі: {', '.join(models) or '—'}", models


def test_strata(base_url: str = "", timeout: float = 5.0) -> tuple[bool, str]:
    """Перевірка локальної Strata: GET /models без ключа."""
    url = (base_url or config.STRATA_URL).rstrip("/")
    try:
        r = requests.get(url + "/models", timeout=timeout)
        r.raise_for_status()
        models = [m.get("id", "") for m in r.json().get("data", [])]
    except requests.exceptions.RequestException:
        return False, (f"Strata не відповідає на {url}. Запустіть сервер Strata з моделлю Qwen4 "
                       "(і закрийте важкі програми на відеокарті).")
    except ValueError:
        return False, "Відповідь Strata не схожа на OpenAI /models."
    return True, f"З'єднання OK. Strata: {', '.join(models) or 'модель завантажується'}"


def ollama_models(host: str = "", timeout: float = 5.0) -> list[str]:
    """Моделі, завантажені в локальну Ollama (для списку вибору в налаштуваннях); порожньо, якщо вона не відповідає."""
    try:
        r = requests.get((host or config.HOST).rstrip("/") + "/api/tags", timeout=timeout)
        r.raise_for_status()
        return [m.get("name", "") for m in r.json().get("models", []) if m.get("name")]
    except (requests.exceptions.RequestException, ValueError):
        return []


def test_ollama(model: str = "", host: str = "", timeout: float = 5.0) -> tuple[bool, str]:
    """Перевірка локальної Ollama: сервер відповідає на /api/tags і потрібна модель завантажена."""
    host = (host or config.HOST).rstrip("/")
    model = (model or config.LOCAL_MODEL).strip()
    try:
        r = requests.get(host + "/api/tags", timeout=timeout)
        r.raise_for_status()
        names = [m.get("name", "") for m in r.json().get("models", [])]
    except requests.exceptions.RequestException:
        return False, "Ollama не відповідає (запустіть застосунок Ollama або `ollama serve`)."
    except ValueError:
        return False, "Відповідь Ollama не схожа на /api/tags."
    if model in names or f"{model}:latest" in names:
        return True, f"З'єднання OK. Модель {model} є локально."
    return False, f"Ollama працює, але моделі {model} нема. Завантажте: ollama pull {model}"
