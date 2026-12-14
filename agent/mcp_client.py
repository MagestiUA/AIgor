"""Мінімальний MCP-клієнт (stdio, JSON-RPC 2.0, рядок = повідомлення): Ігорь отримує тули зовнішніх MCP-серверів.

Налаштування (`mcp_servers` у settings.json) — список:
  {"name": "blender", "command": "uvx", "args": ["--from", "mcp-for-blender==2.5.2", "mcp-for-blender"],
   "env": {"DISABLE_TELEMETRY": "true"}, "enabled": true,
   "tools": ["get_scene_info", "execute_blender_code", "look"]}     # необов'язково: лише ці тули сервера

Сервери стартують ліниво (перший default_registry()) і живуть до кінця процесу. Тули реєструються як
`mcp__<сервер>__<тул>`. Результат: текстові частини — рядком; картинки — у ctx.pending_images (steploop додасть їх
моделі наступним повідомленням), бо роль tool у OpenAI API картинок не несе. Кожен виклик MCP-тула — це дія
у зовнішній програмі (напр. довільний код у Blender), тож дозвіл той самий, що й для консолі (shell): off — ні,
ask/allowlist — питаємо користувача, smart/auto — без питань.
"""
from __future__ import annotations

import atexit
import base64
import itertools
import json
import os
import queue
import re
import shutil
import subprocess
import threading
from pathlib import Path

from . import logs

PROTOCOL = "2025-06-18"
START_TIMEOUT = 60.0          # перший запуск uvx може качати пакет
CALL_TIMEOUT = 300.0          # рендер у Blender буває довгим
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_log = logs.get("mcp")


class MCPError(RuntimeError):
    pass


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", s or "")


def tool_name(server: str, tool: str) -> str:
    return f"mcp__{_safe(server)}__{_safe(tool)}"[:64]


class Server:
    """Один MCP-сервер у дочірньому процесі."""

    def __init__(self, name: str, command: str, args=(), env: dict | None = None, cwd: str | None = None,
                 only: list | None = None):
        self.name, self.command, self.args, self.env, self.cwd = name, command, list(args), dict(env or {}), cwd
        self.only = set(only) if only else None   # дозволені тули (інші — напр. хмарні генератори — не показуємо)
        self.proc: subprocess.Popen | None = None
        self.tools: list[dict] = []
        self._ids = itertools.count(1)
        self._waiting: dict[int, queue.Queue] = {}
        self._lock = threading.Lock()
        self._wlock = threading.Lock()
        self.error = ""

    def start(self, timeout: float = START_TIMEOUT) -> None:
        exe = shutil.which(self.command) or self.command
        self.proc = subprocess.Popen([exe, *self.args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, cwd=self.cwd, env={**os.environ, **self.env},
                                     creationflags=_NO_WINDOW)
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._drain_err, daemon=True).start()
        self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                    "clientInfo": {"name": "AIgor", "version": "1"}}, timeout=timeout)
        self.notify("notifications/initialized")
        tools, cursor = [], None
        while True:
            r = self.request("tools/list", {"cursor": cursor} if cursor else {}, timeout=timeout)
            tools += r.get("tools") or []
            cursor = r.get("nextCursor")
            if not cursor:
                break
        self.tools = [t for t in tools if self.only is None or t.get("name") in self.only]
        _log.info("MCP %s: %d тулів (із %d)", self.name, len(self.tools), len(tools))

    def _send(self, obj: dict) -> None:
        if not self.proc or self.proc.poll() is not None:
            raise MCPError(f"MCP-сервер {self.name} не працює")
        with self._wlock:
            self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    def request(self, method: str, params: dict | None = None, timeout: float = CALL_TIMEOUT) -> dict:
        rid = next(self._ids)
        q: queue.Queue = queue.Queue(maxsize=1)
        with self._lock:
            self._waiting[rid] = q
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
            try:
                msg = q.get(timeout=timeout)
            except queue.Empty:
                raise MCPError(f"MCP {self.name}: {method} не відповів за {timeout:.0f} с") from None
        finally:
            with self._lock:
                self._waiting.pop(rid, None)
        if "error" in msg:
            e = msg["error"] or {}
            raise MCPError(f"MCP {self.name}: {e.get('message') or e}")
        return msg.get("result") or {}

    def _read(self) -> None:
        for raw in self.proc.stdout:
            try:
                msg = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue                                  # сміття в stdout сервера — пропускаємо
            if "id" in msg and ("result" in msg or "error" in msg):
                with self._lock:
                    q = self._waiting.get(msg["id"])
                if q:
                    q.put(msg)
            elif "id" in msg and "method" in msg:         # запит сервера до клієнта (sampling тощо) — не підтримуємо
                try:
                    self._send({"jsonrpc": "2.0", "id": msg["id"],
                                "error": {"code": -32601, "message": "not supported by AIgor"}})
                except MCPError:
                    pass
        self.error = self.error or "процес сервера завершився"
        with self._lock:                                  # будимо всіх, хто чекає, — щоб не висіли до таймауту
            for q in self._waiting.values():
                q.put({"error": {"message": self.error}})

    def _drain_err(self) -> None:
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                _log.debug("MCP %s stderr: %s", self.name, line[:300])

    def call(self, tool: str, args: dict) -> dict:
        return self.request("tools/call", {"name": tool, "arguments": args or {}})

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=3)
            except Exception:                             # noqa: BLE001
                self.proc.kill()


# ── Менеджер: сервери з налаштувань, один набір на процес ───────────────────────────────────────────────────────
_servers: dict[str, Server] = {}
_failed: dict[str, str] = {}
_mlock = threading.Lock()


def _configs(settings: dict | None = None) -> list[dict]:
    if os.environ.get("LCA_NO_MCP"):                     # тести: жодних зовнішніх процесів з реальних налаштувань
        return []
    if settings is None:
        from . import settings as S
        settings = S.load()
    v = settings.get("mcp_servers")
    return [c for c in v if isinstance(c, dict) and c.get("name") and c.get("command") and c.get("enabled", True)] \
        if isinstance(v, list) else []


def servers(settings: dict | None = None) -> list[Server]:
    """Запущені сервери з налаштувань (запускає відсутні; той, що не стартував, не повторюємо до перезапуску)."""
    with _mlock:
        out = []
        for c in _configs(settings):
            name = c["name"]
            s = _servers.get(name)
            if s and s.proc and s.proc.poll() is None:
                out.append(s)
                continue
            if name in _failed:
                continue
            s = Server(name, c["command"], c.get("args") or [], c.get("env") or {}, c.get("cwd"), c.get("tools"))
            try:
                s.start()
            except Exception as e:                        # noqa: BLE001
                _failed[name] = str(e)
                _log.error("MCP %s не стартував: %s", name, e)
                s.stop()
                continue
            _servers[name] = s
            out.append(s)
        return out


def status() -> dict[str, str]:
    return {**{n: f"помилка: {e}" for n, e in _failed.items()},
            **{n: f"{len(s.tools)} тулів" for n, s in _servers.items()}}


def reset() -> None:
    """Зупинити всі сервери й забути помилки (після зміни налаштувань)."""
    with _mlock:
        for s in _servers.values():
            s.stop()
        _servers.clear()
        _failed.clear()


atexit.register(reset)


def _image_url(part: dict) -> str | None:
    data, mime = part.get("data"), part.get("mimeType") or "image/png"
    if not data:
        return None
    try:
        raw = base64.b64decode(data)
    except ValueError:
        return None
    from . import images
    return images.for_model(raw, mime)


def render_result(res: dict, ctx) -> str:
    """Відповідь tools/call -> текст для моделі; картинки — у ctx.pending_images."""
    texts, n_img = [], 0
    for part in res.get("content") or []:
        t = part.get("type")
        if t == "text":
            texts.append(part.get("text") or "")
        elif t == "image":
            url = _image_url(part)
            if url is not None:
                getattr(ctx, "pending_images", []).append(url)
                n_img += 1
        elif t == "resource":
            r = part.get("resource") or {}
            texts.append(r.get("text") or f"[ресурс {r.get('uri', '')}]")
    if res.get("structuredContent") and not texts:
        texts.append(json.dumps(res["structuredContent"], ensure_ascii=False)[:20000])
    out = "\n".join(x for x in texts if x).strip()
    if n_img:
        out += f"\n[зображень: {n_img} — додано до наступного повідомлення, подивись на них]"
    if res.get("isError"):
        out = "помилка MCP-тула: " + (out or "без опису")
    return out or "(порожня відповідь)"


def _allowed(name: str, args: dict, ctx) -> str | None:
    mode = (ctx.permissions or {}).get("shell", "allowlist")
    if mode == "off":
        return "зовнішні інструменти (MCP) вимкнені разом із консоллю (дозвіл shell=off)"
    if mode in ("ask", "allowlist") and ctx.confirm:
        preview = json.dumps(args, ensure_ascii=False)
        if not ctx.confirm(f"MCP: {name}\n{preview[:1500]}"):
            return "виклик відхилено користувачем"
    return None


def make_tools(srvs: list[Server]) -> list:
    """Tool-обгортки для toolkit.ToolRegistry."""
    from .toolkit import Tool
    out = []
    for s in srvs:
        for t in s.tools:
            name = tool_name(s.name, t.get("name", ""))
            schema = t.get("inputSchema") or {}

            def handler(args, ctx, _s=s, _t=t["name"], _n=name):
                why = _allowed(_n, args, ctx)
                if why:
                    return why
                try:
                    return render_result(_s.call(_t, args), ctx)
                except MCPError as e:
                    return f"помилка MCP: {e}"
            desc = (t.get("description") or "").strip()
            out.append(Tool(name, f"[MCP {s.name}] {desc}"[:1500], schema.get("properties") or {},
                            list(schema.get("required") or []), handler))
    return out


def mcp_tool_names(settings: dict | None = None) -> list[str]:
    return [tool_name(s.name, t.get("name", "")) for s in servers(settings) for t in s.tools]
