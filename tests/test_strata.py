"""Офлайн-тест agent/strata.py: автозапуск Strata (тека, блокувальники, рушій, успіх/провал) і те, що клієнт
пробує автозапуск рівно раз. Справжніх процесів не запускаємо (subprocess.run/ping/tasklist підмінені),
налаштування передаємо dict-ом, файли — лише в tempdir."""
import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent import strata
from agent.llm_openai import OpenAIClient


def _fake_strata(root: Path) -> Path:
    d = root / "Strata"
    (d / "terminal" / "current" / "bin").mkdir(parents=True)
    (d / "terminal" / "current" / "bin" / "strata.cmd").write_text("@echo off\n")
    return d


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        body = b'{"choices": [{"message": {"role": "assistant", "content": "ok"}}], "usage": {}}'
        self.send_response(200); self.end_headers(); self.wfile.write(body)


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    d = _fake_strata(tmp)

    # тека: з налаштувань; неіснуюча/без strata.cmd -> None
    assert strata.strata_dir({"strata_dir": str(d)}) == d
    assert strata.strata_dir({"strata_dir": str(tmp / "нема")}) is None
    with mock.patch.dict("os.environ", {"LCA_STRATA_DIR": ""}):
        assert strata.strata_dir({"strata_dir": ""}) is None

    # рушій: віртуалізований LOCALAPPDATA застосунку Claude має перевагу, звичайний — якщо там рушій
    local = tmp / "Local"
    virt = local / "Packages" / "Claude_abc" / "LocalCache" / "Local"
    (virt / "Strata" / "components" / "shapes").mkdir(parents=True)
    assert strata.engine_localappdata({"LOCALAPPDATA": str(local)}) == str(virt)
    local2 = tmp / "Local2"
    (local2 / "Strata" / "components" / "x").mkdir(parents=True)
    assert strata.engine_localappdata({"LOCALAPPDATA": str(local2)}) == str(local2)
    assert strata.engine_localappdata({"LOCALAPPDATA": str(tmp / "порожньо")}) is None

    s = {"strata_dir": str(d)}
    url = "http://127.0.0.1:1/v1"
    # уже працює -> нічого не запускаємо
    with mock.patch.object(strata, "ping", return_value=True), mock.patch.object(strata.subprocess, "run") as run:
        assert strata.ensure_running(url, s) == (True, "") and not run.called
    # тека не задана -> пояснення
    with mock.patch.object(strata, "ping", return_value=False), mock.patch.dict("os.environ", {"LCA_STRATA_DIR": ""}):
        ok, why = strata.ensure_running(url, {})
        assert not ok and "Тека Strata" in why
    # працює Unreal -> не запускаємо
    with mock.patch.object(strata, "ping", return_value=False), \
            mock.patch.object(strata, "blockers_running", return_value=["UnrealEditor.exe"]), \
            mock.patch.object(strata.subprocess, "run") as run:
        ok, why = strata.ensure_running(url, s)
        assert not ok and "UnrealEditor" in why and not run.called
    # рушія нема -> не запускаємо (і нічого не качаємо)
    with mock.patch.object(strata, "ping", return_value=False), \
            mock.patch.object(strata, "blockers_running", return_value=[]), \
            mock.patch.object(strata, "engine_localappdata", return_value=None), \
            mock.patch.object(strata.subprocess, "run") as run:
        ok, why = strata.ensure_running(url, s)
        assert not ok and "рушій" in why and not run.called
    # успіх: запуск з правильними env/аргументами, сигнал для main.py
    pings = iter([False, True])
    with mock.patch.object(strata, "ping", side_effect=lambda *a, **k: next(pings)), \
            mock.patch.object(strata, "blockers_running", return_value=[]), \
            mock.patch.object(strata, "engine_localappdata", return_value=str(virt)), \
            mock.patch.object(strata.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run, \
            mock.patch("builtins.print") as pr:
        assert strata.ensure_running(url, s) == (True, "")
        args, kw = run.call_args
        assert args[0][0] == str(strata.launcher(d)) and "--port" in args[0] and "8080" in args[0]
        assert args[0][-2:] == ["--data-dir", str(d / "models")]
        assert kw["env"]["LOCALAPPDATA"] == str(virt) and kw["env"]["STRATA_DATA_DIR"] == str(d)
        assert any("STRATA_STARTED:" in str(c) for c in pr.call_args_list)
    # запуск провалився -> пояснення з хвостом виводу
    with mock.patch.object(strata, "ping", return_value=False), \
            mock.patch.object(strata, "blockers_running", return_value=[]), \
            mock.patch.object(strata, "engine_localappdata", return_value=str(virt)), \
            mock.patch.object(strata.subprocess, "run",
                              return_value=SimpleNamespace(returncode=2, stdout="a\nb\nout of memory", stderr="")), \
            mock.patch.object(strata, "LATE_WAIT", 0.2):
        ok, why = strata.ensure_running(url, s)
        assert not ok and "out of memory" in why
    # launch здався (код 6), а сервер піднявся пізніше сам -> успіх, і Ігорь потім його зупинить
    pings = iter([False, False] + [True] * 5)
    with mock.patch.object(strata, "ping", side_effect=lambda *a, **k: next(pings)), \
            mock.patch.object(strata, "blockers_running", return_value=[]), \
            mock.patch.object(strata, "engine_localappdata", return_value=str(virt)), \
            mock.patch.object(strata.time, "sleep"), \
            mock.patch("builtins.print") as pr, \
            mock.patch.object(strata.subprocess, "run",
                              return_value=SimpleNamespace(returncode=6, stdout="lost the host", stderr="")):
        ok, why = strata.ensure_running(url, s)
        assert ok and not why, why
        assert any("STRATA_STARTED:" in str(c) for c in pr.call_args_list)

    # клієнт: сервер мовчить -> автозапуск рівно раз; після нього запит іде
    srv = HTTPServer(("127.0.0.1", 0), H)
    port = srv.server_port
    srv.server_close()                       # порт вільний: перший запит отримає відмову з'єднання
    c = OpenAIClient(base_url=f"http://127.0.0.1:{port}/v1", api_key="local", flavor="strata",
                     wake_timeout=5, retry_delay=0.05)
    calls = []

    def up():
        calls.append(1)
        s2 = HTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=s2.serve_forever, daemon=True).start()
        up.srv = s2
        return True, ""
    c.autostart = up
    try:
        assert c.chat([{"role": "user", "content": "x"}])["content"] == "ok" and len(calls) == 1
    finally:
        up.srv.shutdown()
    # автозапуск відмовив -> одразу зрозуміла помилка, без хвилин ретраїв
    c2 = OpenAIClient(base_url="http://127.0.0.1:1/v1", api_key="local", flavor="strata", wake_timeout=30, retry_delay=0.05)
    c2.autostart = lambda: (False, "працює UnrealEditor.exe")
    try:
        c2.chat([{"role": "user", "content": "x"}])
        assert False
    except RuntimeError as e:
        assert "UnrealEditor" in str(e)
    # ліміт токенів картинки: правимо лише vision.gpu/max_tokens конфігу моделі, решту не чіпаємо
    loc = tmp / "vt"
    assert not strata.set_vision_config(str(loc))                      # конфігу ще немає — нічого
    cfgp = loc / "Strata" / "install" / strata.INSTALL_CFG
    cfgp.parent.mkdir(parents=True)
    cfgp.write_text(json.dumps({"ctx": 327680, "vision": {"gpu": False, "max_tokens": 300}}), encoding="utf-8")
    assert strata.set_vision_config(str(loc)) and not strata.set_vision_config(str(loc))
    got = json.loads(cfgp.read_text(encoding="utf-8"))
    assert got == {"ctx": 327680, "vision": {"gpu": True, "max_tokens": strata.VISION_TOKENS}}, got
    print("OK: strata — тека, рушій (віртуалізований AppData), блокувальники, запуск/провал, автозапуск у клієнті")


if __name__ == "__main__":
    main()
