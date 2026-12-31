"""Автозапуск локальної Strata (Qwen4) для бекенда "strata".

Коли Strata не відповідає, клієнт один раз просить ensure_running(): та запускає `strata.cmd launch ...` з теки,
вказаної в налаштуваннях (`strata_dir`, або env LCA_STRATA_DIR), і чекає, поки модель завантажиться (~1 хв).

Правила:
  * не запускаємо, поки працюють важкі для відеокарти програми (BLOCKERS: Unreal Editor, гра) — модель займає
    майже всю відеопам'ять;
  * нічого не завантажуємо: якщо рушія Strata немає, кажемо про це (launch --yes міг би сам його качати);
  * рушій Strata живе в %LOCALAPPDATA%\\Strata. Якщо Strata ставили із застосунку Claude (MSIX), він лежить у
    віртуалізованому %LOCALAPPDATA%\\Packages\\Claude_*\\LocalCache\\Local — тоді підставляємо цю теку як LOCALAPPDATA;
  * якщо Strata підняли МИ, повідомляємо STRATA_STARTED:<тека> (agent/children.py) — main.py зупинить її при закритті Ігоря.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import requests

from . import children, logs

BLOCKERS = ("UnrealEditor", "FishingDreams")
LAUNCH_ARGS = ["launch", "--model", "ud-iq4_xs", "--family", "qwen4-35b-a3b", "--context", "320k", "--kv", "q4_0",
               "--vision", "gpu", "--tune", "skip", "--access", "local", "--port", "8080", "--yes", "--no-tui"]
LAUNCH_TIMEOUT = 600
# launch буває здається раніше за саму Strata («the launcher lost the host while the model started»): поки 20 ГБ моделі
# вантажаться в RAM, Windows підвисає, launch вважає сервер мертвим і виходить з кодом 6 — а сервер за хвилину
# відповідає. Тому після провалу launch ще чекаємо сервер.
LATE_WAIT = 180
# Зір: на відеокарті й до 1024 токенів на картинку (~1280x800). Strata на карті < 24 ГБ сама ставить процесор і 300
# токенів (~640x480): дрібні деталі розмиваються, а 1024 на процесорі кодуються ~10 с. Для Qwen4 launch ігнорує слово
# `--vision gpu` — пристрій і ліміт він бере із «запам'ятованого» конфігу моделі (install\strata-<модель>.json, vision).
VISION_TOKENS = 1024
INSTALL_CFG = "strata-qwen4-35b-a3b-ud-iq4_xs.json"
_lock = threading.Lock()
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def strata_dir(settings: dict | None = None) -> Path | None:
    """Тека Strata (там terminal\\current\\bin\\strata.cmd і models); None — не задано або не та тека."""
    if settings is None:
        from . import settings as S
        settings = S.load()
    raw = (settings.get("strata_dir") or os.environ.get("LCA_STRATA_DIR") or "").strip()
    if not raw:
        return None
    d = Path(raw)
    return d if launcher(d).is_file() else None


def launcher(d: Path) -> Path:
    return d / "terminal" / "current" / "bin" / "strata.cmd"


def _has_engine(local: Path) -> bool:
    comp = local / "Strata" / "components"
    try:
        return comp.is_dir() and any(comp.iterdir())
    except OSError:
        return False


def engine_localappdata(environ=None) -> str | None:
    """LOCALAPPDATA, у якому лежить рушій Strata: звичайний або віртуалізований застосунку Claude."""
    environ = os.environ if environ is None else environ
    local = Path(environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    cands = sorted(local.glob("Packages/Claude_*/LocalCache/Local")) + [local]
    for c in cands:
        if _has_engine(c):
            return str(c)
    return None


def set_vision_config(local: str, tokens: int = VISION_TOKENS) -> bool:
    """Записати зір на відеокарті й ліміт токенів картинки в конфіг моделі Strata (його читає launch). True — змінили. Конфігу ще немає
    (перший запуск після встановлення) — нічого: Strata створить свій, а ми виправимо його наступного разу."""
    p = Path(local) / "Strata" / "install" / INSTALL_CFG
    try:
        cfg = json.loads(p.read_text(encoding="utf-8-sig"))
        vis = cfg.get("vision")
        wanted = {"gpu": True, "max_tokens": tokens}
        if not isinstance(vis, dict) or all(vis.get(k) == v for k, v in wanted.items()):
            return False
        vis.update(wanted)
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except (OSError, ValueError):
        return False


def blockers_running() -> list[str]:
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=15,
                             creationflags=_NO_WINDOW).stdout
    except Exception:                                    # noqa: BLE001 — не змогли перевірити: не блокуємо
        return []
    names = {ln.split('","')[0].strip('"') for ln in out.splitlines() if ln.startswith('"')}
    return sorted({n for n in names for b in BLOCKERS if n.lower().startswith(b.lower())})


def ping(base_url: str, timeout: float = 3.0) -> bool:
    try:
        return requests.get(base_url.rstrip("/") + "/models", timeout=timeout).ok
    except requests.exceptions.RequestException:
        return False


def wait_up(base_url: str, seconds: float, step: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if ping(base_url, timeout=3):
            return True
        time.sleep(step)
    return ping(base_url, timeout=3)


def _env(d: Path, local: str) -> dict:
    return {**os.environ, "LOCALAPPDATA": local, "STRATA_DATA_DIR": str(d), "STRATA_SOURCE": "huggingface"}


def ensure_running(base_url: str, settings: dict | None = None) -> tuple[bool, str]:
    """Запустити Strata, якщо вона мовчить. (ok, пояснення для користувача, якщо не вийшло)."""
    with _lock:                                          # два запити одночасно не запускають два сервери
        if ping(base_url):
            return True, ""
        d = strata_dir(settings)
        if d is None:
            return False, ("Strata не запущена, а теку Strata не вказано в налаштуваннях (Налаштування → "
                           "«Локально (Strata)» → «Тека Strata»), тож запустити її сам Ігорь не може.")
        busy = blockers_running()
        if busy:
            return False, (f"Strata не запущена. Запускати її зараз не буду: працює {', '.join(busy)}, а модель "
                           "займає майже всю відеопам'ять. Закрийте їх і повторіть запит.")
        local = engine_localappdata()
        if local is None:
            return False, "Strata не запущена, а її рушій не знайдено (%LOCALAPPDATA%\\Strata). Встановіть Strata."
        log = logs.get("llm")
        if set_vision_config(local):
            log.info("Strata: зір на відеокарті, до %d токенів на картинку", VISION_TOKENS)
        log.info("запускаю Strata з %s (LOCALAPPDATA=%s)", d, local)
        # ДО запуску: якщо Ігоря закриють, поки модель вантажиться (~1 хв), її теж треба зупинити
        children.announce(f"STRATA_STARTED:{d}")
        t0 = time.monotonic()
        try:
            r = subprocess.run([str(launcher(d)), *LAUNCH_ARGS, "--data-dir", str(d / "models")], env=_env(d, local),
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=LAUNCH_TIMEOUT, creationflags=_NO_WINDOW)
        except subprocess.TimeoutExpired:
            return False, f"Strata не запустилась за {LAUNCH_TIMEOUT // 60} хв."
        except OSError as e:
            return False, f"Не вдалося запустити Strata: {e}"
        if (r.returncode != 0 or not ping(base_url, timeout=10)) and not wait_up(base_url, LATE_WAIT):
            tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
            log.error("Strata не запустилась (код %s): %s", r.returncode, " | ".join(tail))
            return False, "Strata не запустилась: " + (" ".join(tail)[-300:] or f"код {r.returncode}")
        if r.returncode != 0:
            log.warning("launch повернув код %s, але Strata піднялась сама", r.returncode)
        log.info("Strata запущена за %.0f с", time.monotonic() - t0)
        return True, ""


def stop(d: str | Path) -> tuple[bool, str]:
    """Зупинити Strata (лише ту, яку запустив Ігорь — викликає main.py). (ok, останні рядки виводу)."""
    d = Path(d)
    local = engine_localappdata() or os.environ.get("LOCALAPPDATA", "")
    try:
        r = subprocess.run([str(launcher(d)), "launch", "--stop"], env=_env(d, local), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
                           creationflags=_NO_WINDOW)
    except Exception as e:                               # noqa: BLE001 — закриття Ігоря не має падати
        return False, str(e)
    return r.returncode == 0, " | ".join((r.stdout + r.stderr).strip().splitlines()[-3:])
