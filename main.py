"""Точка входу Ігоря (local-code-agent): піднімає сервер і відкриває застосунок у
нативному вікні (pywebview, WebView2 на Windows) — без вкладки браузера.

Зручно з PyCharm: відкрий цей файл і натисни ▶ Run (інтерпретатор — .venv проєкту).

Режими:
  (за замовчуванням)  dev: `reflex run` у дочірньому процесі + вікно. Реальний URL
                      читаємо З ВИВОДУ дочірнього процесу (Reflex сам падає на інший порт,
                      якщо 3000/3001/8000 зайняті). Потребує Node/Bun (Reflex ставить сам).
  --prod              БЕЗ Node/Bun: зібраний `reflex export` фронтенд віддає бекенд на
                      вільному порту (agent/serve.py). Це ж режим готового .exe.
  --prod --no-window  те саме, але без вікна: друкує URL (для перевірок/тестів).
  --dev               класичний браузерний dev-режим у цьому процесі (devtools).
  --serve <port>      ВНУТРІШНІЙ: бекенд зі статикою (його запускає лаунчер як дочірній процес).

Сервер — ОКРЕМИЙ ПРОЦЕС, не потік: Granian/Reflex реєструє signal-handler, що працює
лише в головному потоці головного інтерпретатора ("signal only works in main thread").
Решта аргументів dev-режиму передається далі в `reflex run`.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
APP_URL_RE = re.compile(r"App running at: (http://\S+)")
STARTUP_TIMEOUT = 60.0
# :8000 на цій машині тримає "привид" — порт LISTENING, але PID-власник вже не
# існує (WSL2/Hyper-V NAT-артефакт). Не ліземо в WSL/Docker — просто стартуємо
# на іншому, вільному порту за дефолтом. Перекривається власним --backend-port.
DEFAULT_BACKEND_PORT = 8006
MIN_WINDOW = (640, 480)      # верстка (lca_web) перевірена до ~600 px: сайдбар вужчає, контроли переносяться

# Геометрія вікна — окремий файл від agent/settings.py (тема/шрифти), щоб два
# процеси (цей лаунчер і Reflex-бекенд) не затирали одне одному ключі: main.py
# піднімає Reflex як ОКРЕМИЙ процес, тож спільний файл без координації між
# процесами — ризик гонки запису.
WINDOW_FILE = Path.home() / ".local-code-agent" / "window.json"
DEFAULT_GEOMETRY = {"width": 1280, "height": 860, "x": None, "y": None}


def _virtual_screen() -> tuple[int, int, int, int] | None:
    """Прямокутник усіх моніторів (x, y, w, h) за Windows; None, якщо дізнатись не вдалось."""
    try:
        import ctypes
        u = ctypes.windll.user32
        r = (u.GetSystemMetrics(76), u.GetSystemMetrics(77), u.GetSystemMetrics(78), u.GetSystemMetrics(79))
        return r if r[2] > 0 and r[3] > 0 else None
    except Exception:
        return None


def _monitors() -> list[tuple[int, int, int, int, bool]] | None:
    """Робочі області всіх моніторів (x, y, w, h, основний?) — у тих самих координатах, що й позиція вікна (той самий
    процес, той самий DPI-контекст). Без панелі задач. None, якщо дізнатись не вдалось (не Windows)."""
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                        ("dwFlags", wintypes.DWORD)]

        out: list = []
        proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT),
                                    wintypes.LPARAM)

        def cb(hmon, _hdc, _rect, _lp):
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                r = mi.rcWork
                out.append((r.left, r.top, r.right - r.left, r.bottom - r.top, bool(mi.dwFlags & 1)))
            return True

        user32.EnumDisplayMonitors(None, None, proc_t(cb), 0)
        return out or None
    except Exception:
        return None


TITLE_H = 32           # висота рядка заголовка, за який вікно можна схопити й перетягнути


def title_on_screen(geo: dict, monitors) -> bool:
    """Чи видно рядок заголовка (без кнопок праворуч) хоча б на одному моніторі настільки, щоб схопити вікно мишею.
    Перевіряємо МОНІТОРИ, а не їхній спільний прямокутник: монітори різного розміру лишають «мертві зони» (вікно з
    кутом під нижнім краєм верхнього монітора й праворуч від основного — у прямокутнику, але на жодному екрані)."""
    x, y, w = int(geo["x"]), int(geo["y"]), int(geo["width"])
    left, right = x + 8, max(x + 8 + 40, x + w - 140)           # 140 px праворуч — кнопки «згорнути/закрити»
    top, bottom = y, y + TITLE_H
    need_w = min(100, right - left)
    for mx, my, mw, mh, _primary in monitors:
        iw = min(right, mx + mw) - max(left, mx)
        ih = min(bottom, my + mh) - max(top, my)
        if iw >= need_w and ih >= 16:
            return True
    return False


def _primary(monitors) -> tuple[int, int, int, int]:
    for mx, my, mw, mh, primary in monitors:
        if primary:
            return mx, my, mw, mh
    mx, my, mw, mh, _ = monitors[0]
    return mx, my, mw, mh


def centered_on_primary(geo: dict, monitors) -> dict:
    """Вікно по центру робочої області основного монітора, зменшене так, щоб на нього влізти (з полями)."""
    px, py, pw, ph = _primary(monitors)
    w = max(min(int(geo["width"]), pw - 40), min(MIN_WINDOW[0], pw))
    h = max(min(int(geo["height"]), ph - 40), min(MIN_WINDOW[1], ph))
    return {**geo, "width": w, "height": h, "x": px + max(0, (pw - w) // 2), "y": py + max(0, (ph - h) // 2)}


def sane_geometry(geo: dict, screen: tuple[int, int, int, int] | None, monitors=None) -> dict:
    """Геометрія, з якою вікно гарантовано з'явиться на екрані. Мінімізоване вікно Windows віддає координати
    ≈ -25600 і мізерний розмір — їх не можна запам'ятовувати (вікно «запущене», але ніде не видно).
    Розмір — не менший за min_size. Якщо відомі монітори — позицію лишаємо лише коли рядок заголовка видно на одному
    з них (title_on_screen), інакше ставимо вікно по центру основного монітора (і зменшуємо, якщо не влазить).
    Без моніторів — давня перевірка: верхній лівий кут (з запасом 60 px) всередині спільного прямокутника екранів."""
    g = dict(geo)
    w, h = int(g.get("width") or 0), int(g.get("height") or 0)
    if w < MIN_WINDOW[0] or h < MIN_WINDOW[1]:               # сміттєвий (згорнутий) розмір — беремо типовий
        w, h = DEFAULT_GEOMETRY["width"], DEFAULT_GEOMETRY["height"]
    g["width"], g["height"] = w, h
    x, y = g.get("x"), g.get("y")
    if x is None or y is None:
        g["x"] = g["y"] = None
        if monitors:
            px, py, pw, ph = _primary(monitors)
            if w > pw or h > ph:                             # без позиції, але більше за основний монітор — зменшуємо
                g = centered_on_primary(g, monitors)
    elif monitors:
        if not title_on_screen(g, monitors):
            g = centered_on_primary(g, monitors)
    elif screen:
        sx, sy, sw, sh = screen
        if not (sx - 20 <= x <= sx + sw - 60 and sy - 20 <= y <= sy + sh - 60):
            g["x"] = g["y"] = None
    elif x < -10000 or y < -10000:
        g["x"] = g["y"] = None
    return g


def _load_geometry() -> dict:
    try:
        d = json.loads(WINDOW_FILE.read_text(encoding="utf-8"))
        return sane_geometry({**DEFAULT_GEOMETRY, **d}, _virtual_screen(), _monitors())
    except Exception:
        return dict(DEFAULT_GEOMETRY)


def _save_geometry(window) -> None:
    try:
        g = {"width": window.width, "height": window.height, "x": window.x, "y": window.y}
        # мінімізоване/згорнуте вікно: координати ≈ -25600 і крихітний розмір — не зберігаємо, лишаємо попереднє
        if g["x"] is None or g["y"] is None or g["x"] <= -10000 or g["y"] <= -10000 \
                or g["width"] < MIN_WINDOW[0] or g["height"] < MIN_WINDOW[1]:
            return
        mons = _monitors()
        if mons and not title_on_screen(g, mons):             # заголовок поза моніторами — таку позицію не запам'ятовуємо
            return
        WINDOW_FILE.parent.mkdir(parents=True, exist_ok=True)
        WINDOW_FILE.write_text(json.dumps(g, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _run_reflex_inplace(extra_args: list[str]) -> None:
    """Класичний dev-режим (--dev): reflex run у ЦЬОМУ процесі (як раніше)."""
    os.chdir(ROOT)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    os.environ.setdefault("REFLEX_TELEMETRY_ENABLED", "false")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    from reflex.reflex import cli
    sys.argv = ["reflex", "run", *extra_args]
    cli()


OLLAMA_PID_RE = re.compile(r"OLLAMA_SERVER_PID:(\d+)")
STRATA_RE = re.compile(r"STRATA_STARTED:(.+)")


def _note_child(srv_state: dict, line: str) -> None:
    m = OLLAMA_PID_RE.search(line)
    if m:
        srv_state["ollama_pid"] = int(m.group(1))
    m = STRATA_RE.search(line)
    if m:
        srv_state["strata_dir"] = m.group(1).strip()


def _stop_children(srv_state: dict, log) -> None:
    """Зупинити Ollama/Strata, які підняв ЦЕЙ запуск Ігоря (сигнали — agent/children.py)."""
    from agent import children
    f = srv_state.get("file")
    for line in children.read(f):
        _note_child(srv_state, line)
    _stop_ollama(srv_state.get("ollama_pid"))
    _stop_strata(srv_state.get("strata_dir"), log)
    if f:
        Path(f).unlink(missing_ok=True)


def _start_proc(cmd: list[str], cwd: str | None = None) -> tuple[subprocess.Popen, "queue.Queue[str]", dict]:
    """Підняти дочірній процес. Фоновий потік читає його stdout: друкує кожен рядок
    (лог лишається видимий у консолі), пише його в igor-server.log, виловлює рядок
    "App running at: <url>" (dev) і "OLLAMA_SERVER_PID:<pid>" (agent.llm._ensure_server) —
    щоб завершити Ollama при виході, але лише якщо ЦЕЙ запуск її й підняв."""
    from agent import children
    sig_file = children.new_file()                # сигнали бекенда про підняті сервери (у .exe stdout воркера губиться)
    env = {**os.environ, "REFLEX_TELEMETRY_ENABLED": "false", "PYTHONIOENCODING": "utf-8",
           children.ENV: str(sig_file)}
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    url_q: "queue.Queue[str]" = queue.Queue(maxsize=1)
    srv_state: dict = {"ollama_pid": None, "strata_dir": None, "file": sig_file}
    found = False
    try:
        from agent import logs as _logs
        srv_log = _logs.raw_file_logger("igor-server")
    except Exception:
        srv_log = None

    def _pump() -> None:
        nonlocal found
        for line in proc.stdout:
            try:
                print(line, end="")
            except Exception:                     # консолі може не бути (windowed .exe)
                pass
            if srv_log:
                srv_log.info(line.rstrip())
            if not found:
                m = APP_URL_RE.search(line)
                if m:
                    found = True
                    url_q.put(m.group(1))
            _note_child(srv_state, line)
        if not found:
            url_q.put("")   # процес завершився, не дочекавшись рядка з URL

    threading.Thread(target=_pump, daemon=True).start()
    return proc, url_q, srv_state


def _start_server(extra_args: list[str]):
    """dev: `python main.py --dev ...` у дочірньому процесі."""
    return _start_proc([sys.executable, str(ROOT / "main.py"), "--dev", *extra_args], cwd=str(ROOT))


def _kill_tree(pid: int) -> None:
    """Завершити процес РАЗОМ з усім його деревом дочірніх процесів (Windows:
    taskkill /T). Звичайний proc.terminate()/kill() вбиває лише ОДИН PID — Reflex
    сам підіймає frontend (Bun/Next.js dev-сервер) як СВІЙ дочірній процес, і він
    лишається осиротілим/висить у Task Manager (живий кейс: процес "Bun" після
    закриття застосунку, навіть коли консоль уже сказала "Process finished")."""
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def _stop_server(proc: subprocess.Popen) -> None:
    _kill_tree(proc.pid)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def _stop_ollama(pid: int | None) -> None:
    """Завершити Ollama, але ЛИШЕ якщо ЦЕЙ запуск застосунку сам її підняв (pid
    прийшов через OLLAMA_SERVER_PID у логах бекенда) — якщо Ollama вже працювала
    до старту застосунку, pid тут None і ми її не чіпаємо (могла бути потрібна
    іншим програмам)."""
    if pid:
        _kill_tree(pid)


def _stop_strata(d: str | None, log) -> None:
    """Зупинити Strata, але ЛИШЕ якщо її підняв цей запуск Ігоря (звільнити відеокарту, напр. під Unreal)."""
    if d:
        log.info("зупиняю Strata, яку запустив Ігорь")
        from agent import strata
        ok, out = strata.stop(d)
        (log.info if ok else log.error)("Strata %s: %s", "зупинена" if ok else "НЕ зупинилась", out)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ping(port: int, proc: subprocess.Popen, timeout: float = STARTUP_TIMEOUT) -> bool:
    """Чекати, поки бекенд відповість на /ping (або процес помре)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ping", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.4)
    return False


def _open_window(url: str, log) -> None:
    import webview
    geo = _load_geometry()
    # text_select=False — дефолт pywebview, забороняє виділення/копіювання
    # тексту в усьому вікні (живий кейс: текст у чаті неможливо було виділити).
    from agent import logs as _logs
    window = webview.create_window(
        f"AIgor · {_logs.app_version()}", url, width=geo["width"], height=geo["height"],
        x=geo.get("x"), y=geo.get("y"), min_size=MIN_WINDOW, text_select=True,
    )
    # closing — синхронна подія (блокує закриття до завершення хендлера),
    # тож геометрія читається ДО того, як вікно (і його властивості) зникне.
    window.events.closing += lambda: _save_geometry(window)

    def _relayout(*_a) -> None:
        """WebView2 на широких моніторах інколи не перераховує розкладку після розгортання/зміни вікна
        (інтерфейс жмається в кут, решта біла) — штовхаємо сторінку подією resize."""
        try:
            window.evaluate_js("window.dispatchEvent(new Event('resize'))")
        except Exception:                                   # noqa: BLE001
            pass
    def _ensure_visible(*_a) -> None:
        """Після показу: якщо рядок заголовка не видно на жодному моніторі (збережені/системні координати зламані,
        «мертва зона» між моніторами різного розміру) — ставимо вікно по центру основного монітора й зменшуємо до нього.
        Страхує там, де перевірка геометрії до запуску не спрацювала."""
        try:
            x, y, w, h = window.x, window.y, window.width, window.height
            if x is None or y is None:
                return
            mons = _monitors()
            geo = {"width": w, "height": h, "x": x, "y": y}
            if mons:
                if title_on_screen(geo, mons):
                    return
                fixed = centered_on_primary(geo, mons)
            else:
                if sane_geometry(geo, _virtual_screen())["x"] is not None:
                    return
                import ctypes
                pw, ph = ctypes.windll.user32.GetSystemMetrics(0), ctypes.windll.user32.GetSystemMetrics(1)
                fw, fh = min(max(w, MIN_WINDOW[0]), pw), min(max(h, MIN_WINDOW[1]), ph)
                fixed = {"width": fw, "height": fh, "x": max(0, (pw - fw) // 2), "y": max(0, (ph - fh) // 2)}
            log.warning("вікно поза екраном (x=%s y=%s %sx%s, монітори=%s) — переношу: %s", x, y, w, h, mons, fixed)
            window.resize(fixed["width"], fixed["height"])
            window.move(fixed["x"], fixed["y"])
        except Exception:                                   # noqa: BLE001
            log.exception("не вдалося перевірити/повернути вікно в межі екрана")
    window.events.shown += _ensure_visible
    window.events.loaded += _ensure_visible

    from agent import winmetrics
    log.info("система: %s", winmetrics.system_info())
    def _settled(why: str) -> None:
        """Після затишшя подій: знімок «як є» (видно проблему), штовхач resize, знімок «після»."""
        winmetrics.log_snapshot(window, log, why)
        if winmetrics.layout_problem(winmetrics.page_info(window)):
            _relayout()
            time.sleep(0.4)
            winmetrics.log_snapshot(window, log, why + " після resize-штовхача")
    snap = winmetrics.Debounced(_settled)

    def _on(name: str):
        def h(*a) -> None:
            snap(name + (f" {a}" if a else ""))
        return h
    for _name in ("shown", "loaded", "maximized", "restored", "resized"):
        getattr(window.events, _name).__iadd__(_on(_name))
    from agent import serve, updater

    def _watch_update_flag() -> None:
        """UI (в іншому процесі) просить оновитись: вікно закривається штатно (зберігається геометрія),
        а підміну exe після зупинки сервера робить _run_prod."""
        while True:
            time.sleep(1.0)
            try:
                if updater.restart_requested():
                    log.info("запит на оновлення — закриваю вікно")
                    window.destroy()
                    return
            except Exception:                               # noqa: BLE001
                return
    threading.Thread(target=_watch_update_flag, daemon=True, name="update-flag").start()
    icon = serve.bundle_root() / "assets" / "igor.ico"       # іконка вікна (у .exe беремо з вбудованих assets)
    webview.start(icon=str(icon) if icon.is_file() else None)
    log.info("вікно закрито користувачем")


def _show_error(text: str) -> None:
    """Повідомлення користувачеві, коли консолі немає (.exe без консолі)."""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, "AIgor", 0x10)
    except Exception:
        print(text)


def _run_prod(no_window: bool) -> None:
    """Режим без Node/Bun (і готового .exe): бекенд зі статикою на вільному порту."""
    from agent import logs
    log = logs.setup("igor-launcher")
    port = _free_port()
    cmd = ([sys.executable, "--serve", str(port)] if FROZEN
           else [sys.executable, str(ROOT / "main.py"), "--serve", str(port)])
    log.info("запуск (prod), порт=%d, frozen=%s", port, FROZEN)
    from agent import updater
    updater.clear_stale()
    proc, _q, srv_state = _start_proc(cmd, cwd=None if FROZEN else str(ROOT))
    try:
        if not _wait_ping(port, proc):
            log.error("бекенд не відповів за %.0fс (код виходу=%s)", STARTUP_TIMEOUT, proc.poll())
            _show_error("Сервер Ігоря не запустився. Логи: %USERPROFILE%\\.local-code-agent\\logs\\ "
                        "(igor-server.log, igor-launcher.log).")
            return
        url = f"http://127.0.0.1:{port}"
        log.info("сервер піднявся: %s", url)
        if no_window:
            print(f"URL: {url}", flush=True)
            proc.wait()
        else:
            _open_window(url, log)
    except Exception:
        log.exception("збій лаунчера")
        raise
    finally:
        log.info("зупиняю сервер (код виходу=%s)", proc.poll())
        _stop_server(proc)
        _stop_children(srv_state, log)
        updater.launch_pending_update(log)             # якщо користувач натиснув «Оновити» — підмінити exe й запустити нову


def main() -> None:
    extra = sys.argv[1:]
    if "--serve" in extra:                          # внутрішній режим: бекенд зі статикою
        from agent import serve
        serve.serve(int(extra[extra.index("--serve") + 1]))
        return
    if "--dev" in extra:
        _run_reflex_inplace([a for a in extra if a != "--dev"])
        return
    if FROZEN or "--prod" in extra:
        _run_prod(no_window="--no-window" in extra)
        return

    if "--backend-port" not in extra:
        extra = [*extra, "--backend-port", str(DEFAULT_BACKEND_PORT)]
    from agent import logs
    log = logs.setup("igor-launcher")      # окремий файл: бекенд пише в igor.log
    log.info("запуск, аргументи=%s", extra)
    proc, url_q, srv_state = _start_server(extra)
    try:
        try:
            url = url_q.get(timeout=STARTUP_TIMEOUT)
        except queue.Empty:
            url = ""
        if not url:
            log.error("сервер не повідомив URL за %.0fс (код виходу=%s)", STARTUP_TIMEOUT, proc.poll())
            print(f"Сервер не повідомив URL за {STARTUP_TIMEOUT:.0f}с — дивіться лог вище.")
            return
        log.info("сервер піднявся: %s", url)
        _open_window(url, log)
    except Exception:
        log.exception("збій лаунчера")
        raise
    finally:
        log.info("зупиняю сервер (код виходу=%s)", proc.poll())
        _stop_server(proc)
        _stop_children(srv_state, log)


if __name__ == "__main__":
    multiprocessing.freeze_support()     # обов'язково для .exe: воркери Granian запускаються через spawn
    main()
