"""Сесія = «чат» Claude-Code-стилю: прив'язана до проекту, з дозволами та
історією. Зберігається глобально (один JSON на сесію), тож сайдбар бачить усі
чати з усіх проектів.

Дозволи (керують confirm-колбеком та run_shell):
  edits: "ask" | "auto"
  shell: "off" | "allowlist" | "ask"
"""
from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

SESSIONS_DIR = Path.home() / ".local-code-agent" / "sessions"

DEFAULT_PERMISSIONS = {"edits": "ask", "shell": "smart"}


@dataclass
class Session:
    id: str
    title: str
    project_root: str
    kind: str = "code"                                    # "code" (агент) | "chat" (легкий чат)
    permissions: dict = field(default_factory=lambda: dict(DEFAULT_PERMISSIONS))
    init_scan: bool = False
    plan_first: bool = False                              # завжди планувати наперед
    multiagent: bool = False                              # мультиагентне кодування (незалежний критик; docs/uk/MULTIAGENT_PLAN.md)
    critic_run: str = "ask"                               # запуск коду критиком: allow | ask | deny
    reference_files: list = field(default_factory=list)   # read-only джерела (абс. шляхи)
    extra_dirs: list = field(default_factory=list)        # додаткові теки проєкту (абс. шляхи, читання+запис)
    pending_plan: dict | None = None                    # план, що очікує виконання
    pending_question: dict | None = None                  # питання планувальника, що очікує відповіді
    context_summary: str = ""                             # стислий підсумок розмови (контекст-памʼять)
    summary_upto: int = 0                                 # підсумок покриває messages[:summary_upto]; далі — дослівний хвіст
    topics: list = field(default_factory=list)            # назви тем (chat), що траплялись у цій сесії
    project_id: str = ""                                  # chat-проект (chat_projects.py), "" — жодного
    compressions: list = field(default_factory=list)      # історія стиснень контексту [{what,before,after,name,ts}]
    messages: list = field(default_factory=list)          # [{role, content, kind, meta}]
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)

    def add_message(self, role: str, content: str, kind: str = "text", meta: dict | None = None) -> None:
        self.messages.append({"role": role, "content": content, "kind": kind, "meta": meta or {}})
        self.updated = time.time()

    def add_reference(self, path: str) -> None:
        p = str(path)
        if p not in self.reference_files:
            self.reference_files.append(p)
            self.updated = time.time()

    def remove_reference(self, path: str) -> None:
        if str(path) in self.reference_files:
            self.reference_files.remove(str(path))
            self.updated = time.time()

    def set_pending_plan(self, state) -> None:
        self.pending_plan = asdict(state)
        self.updated = time.time()

    def get_pending_plan(self):
        from .memory import state_from_dict
        return state_from_dict(self.pending_plan) if self.pending_plan else None

    def clear_pending_plan(self) -> None:
        self.pending_plan = None
        self.updated = time.time()

    def set_pending_question(self, q: dict) -> None:
        self.pending_question = q
        self.updated = time.time()

    def clear_pending_question(self) -> None:
        self.pending_question = None
        self.updated = time.time()


def _dir(base: str | Path | None = None) -> Path:
    d = Path(base) if base else SESSIONS_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_session(title: str, project_root: str | Path, permissions: dict | None = None,
                init_scan: bool = False, kind: str = "code") -> Session:
    return Session(
        id=uuid.uuid4().hex[:12],
        title=title,
        project_root=str(project_root),
        kind=kind,
        permissions=permissions or dict(DEFAULT_PERMISSIONS),
        init_scan=init_scan,
    )


def save_session(s: Session, base: str | Path | None = None) -> Path:
    """Атомарно: пишемо поруч у .tmp і підміняємо. Збій посеред запису не має зіпсувати JSON з усією історією чату."""
    p = _dir(base) / f"{s.id}.json"
    data = json.dumps(asdict(s), ensure_ascii=False, indent=2)
    tmp = p.with_suffix(".json.tmp")
    try:
        tmp.write_text(data, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, p)
                break
            except PermissionError:                 # Windows: файл на мить тримає антивірус/індексатор — повторюємо
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except OSError:
        tmp.unlink(missing_ok=True)
        p.write_text(data, encoding="utf-8")        # запасний шлях: як раніше, напряму
    return p


def load_session(sid: str, base: str | Path | None = None) -> Session:
    data = json.loads((_dir(base) / f"{sid}.json").read_text(encoding="utf-8"))
    if "summary_upto" not in data and data.get("context_summary"):
        data["summary_upto"] = len(data.get("messages") or [])   # стара сесія: її підсумок уже покриває всю розмову
    return Session(**data)


def delete_session(sid: str, base: str | Path | None = None) -> None:
    p = _dir(base) / f"{sid}.json"
    if p.exists():
        p.unlink()


def list_sessions(base: str | Path | None = None) -> list[dict]:
    """Короткий перелік для сайдбара (нові згори)."""
    out = []
    for p in sorted(_dir(base).glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            st = p.stat()
            key = (st.st_mtime_ns, st.st_size)
            hit = _META_CACHE.get(str(p))
            if hit and hit[0] == key:                     # файл не змінювався — не парсимо велику історію знову
                out.append(dict(hit[1]))
                continue
            d = json.loads(p.read_text(encoding="utf-8"))
            meta = {"id": d["id"], "title": d["title"],
                    "project_root": d["project_root"], "updated": d.get("updated"),
                    "kind": d.get("kind", "code"), "project_id": d.get("project_id", "")}
            _META_CACHE[str(p)] = (key, meta)
            out.append(dict(meta))
        except Exception:
            pass
    return out


_META_CACHE: dict[str, tuple] = {}
