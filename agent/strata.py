"""Автозапуск локальної Strata (Qwen4) для бекенда "strata".

Коли Strata не відповідає, клієнт один раз просить ensure_running(): та запускає `strata.cmd launch ...` з теки,
вказаної в налаштуваннях (`strata_dir`, або env LCA_STRATA_DIR), і чекає, поки модель завантажиться (~1 хв).

Правила:
  * не запускаємо, поки працюють важкі для відеокарти програми (BLOCKERS: Unreal Editor, гра) — модель займає
    майже всю відеопам'ять;
  * нічого не завантажуємо: якщо рушія Strata немає, кажемо про це (launch --yes міг би сам його качати);
  * рушій Strata живе в %LOCALAPPDATA%\\Strata. Якщо Strata ставили із застосунку Claude (MSIX), він лежить у
    віртуалізованому %LOCALAPPDATA%\\Packages\\Claude_*\\LocalCache\\Local — тоді підставляємо цю теку як LOCALAPPDATA;
  * якщо Strata підняли МИ, друкуємо STRATA_STARTED:<тека> — main.py зупинить її при закритті Ігоря.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

import requests

from . import logs

BLOCKERS = ("UnrealEditor", "FishingDreams")
LAUNCH_ARGS = ["launch", "--model", "ud-iq4_xs", "--family", "qwen4-35b-a3b", "--context", "320k", "--kv", "q4_0",
               "--vision", "cpu", "--tune", "skip", "--access", "local", "--port", "8080", "--yes", "--no-tui"]
LAUNCH_TIMEOUT = 600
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
        log.info("запускаю Strata з %s (LOCALAPPDATA=%s)", d, local)
        t0 = time.monotonic()
        try:
            r = subprocess.run([str(launcher(d)), *LAUNCH_ARGS, "--data-dir", str(d / "models")], env=_env(d, local),
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=LAUNCH_TIMEOUT, creationflags=_NO_WINDOW)
        except subprocess.TimeoutExpired:
            return False, f"Strata не запустилась за {LAUNCH_TIMEOUT // 60} хв."
        except OSError as e:
            return False, f"Не вдалося запустити Strata: {e}"
        if r.returncode != 0 or not ping(base_url, timeout=10):
            tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
            log.error("Strata не запустилась (код %s): %s", r.returncode, " | ".join(tail))
            return False, "Strata не запустилась: " + (" ".join(tail)[-300:] or f"код {r.returncode}")
        log.info("Strata запущена за %.0f с", time.monotonic() - t0)
        print(f"STRATA_STARTED:{d}", flush=True)         # main.py зупинить її при закритті Ігоря
        return True, ""


def stop(d: str | Path) -> None:
    """Зупинити Strata (лише ту, яку запустив Ігорь — викликає main.py)."""
    d = Path(d)
    local = engine_localappdata() or os.environ.get("LOCALAPPDATA", "")
    try:
        subprocess.run([str(launcher(d)), "launch", "--stop"], env=_env(d, local), stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=60, creationflags=_NO_WINDOW)
    except Exception:                                    # noqa: BLE001
        pass
