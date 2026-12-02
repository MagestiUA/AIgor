"""Дослідник із постійною пам'яттю проєкту — мультиагентний режим, етапи 3–4 (docs/uk/MULTIAGENT_PLAN.md).

Без нього виконавець кроку сам шукає, де й що міняти: його вікно забивається пошуками й читаннями, а наступна задача
в тому самому проєкті починає розвідку з нуля. Тепер перед кроком зі змінами:
  * дослідник (окремий цикл, лише читання) отримує задачу, план, крок і СВОЮ пам'ять про проєкт — висновки з минулих
    задач, кожен прив'язаний до відбитків файлів, про які він (як ✓/⚠ у карті проєкту): ✓ файли не змінились — можна
    довіряти; ⚠ змінились — перевірити;
  * складає БРИФ для виконавця (JSON-схемою): які файли, які місця, що саме змінити, які обмеження;
  * нові довготривалі факти про проєкт («де що лежить, як модулі пов'язані, які домовленості») записує у свою пам'ять
    `projects/<ключ>/experts/researcher.json` — наступні задачі в цьому проєкті розвідують менше;
  * виконавець отримує бриф у контексті кроку й починає з указаних місць; якщо бриф неточний — дочитує сам.
Збій дослідника не ламає крок: виконавець просто працює як раніше, без брифу.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config, logs, projectmap
from .agent_loop import is_research_step
from .experts import ExpertHooks, memory_file
from .literals import mask_long
from .steploop import LoopConfig, run_loop
from .toolkit import ToolContext, default_registry

TOOLS = ("read_file", "search", "list_dir")
MAX_ITERS = 6                  # ходів дослідника на один бриф (у ході — кілька читань; далі — висновок зі зібраного)
MEM_MAX = 80                   # висновків на проєкт (витісняються ті, що найдовше не знадобились)
MEM_PICK = 8                   # скільки релевантних висновків показуємо дослідникові
MEM_CHARS = 3000

SYSTEM = (
    "You are the RESEARCHER of a coding team. The coordinator has planned the user's task; an executor is about to do "
    "ONE step of the plan. Before the executor starts, find exactly WHERE and WHAT must change for this step, so the "
    "executor does not have to explore. You only READ: search first (it returns path:line), then read_file with "
    "start_line/limit for the exact lines, list_dir. You cannot edit files or run commands. "
    "Use your project memory (below) first: findings marked ✓ are about files that have NOT changed since - trust them "
    "and read only the exact lines you need; ⚠ means the file changed since - re-check before relying on it. "
    "Be quick: a few targeted reads, not the whole project. Only this step matters, not the whole plan. "
    "Every turn costs time, so when you know several files or places to read, call the tools for ALL of them in ONE "
    "turn (several tool calls in a single reply), not one file per turn. "
    "When you know enough, write your findings briefly WITHOUT tool calls; the brief will be requested as JSON after. "
    "Never paste long values (keys, tokens, base64, big data) - give the file and the place instead. "
    "Answer in the user's language."
)
MAP_HEADER = ("Карта проєкту (автоматично складена; ○ ще не читав · ✓ читав, без змін · ⚠ змінено після читання). "
              "Це підказка, не істина: потрібні місця перевіряй читанням.")
FINALIZE = ("Досить читати. Коротко підсумуй для виконавця: які файли й місця (функції, рядки) стосуються кроку, що "
            "саме там змінити, які обмеження. Не викликай інструменти.")
BRIEF_ASK = (
    "Now give the brief as JSON. targets: where the executor must work - each with path (relative to the project root; "
    "only files you actually saw, or a NEW file the step must create), where (function/class and line numbers), what "
    "(exactly what to change there). notes: constraints and facts the executor must respect (signatures and callers "
    "that must keep working, conventions, how this code is tested). remember: durable facts about THIS project worth "
    "keeping for future tasks (where things live, how modules connect, conventions) - each with topic (a short title), "
    "text (1-3 sentences) and files (the paths the fact is about); skip facts that are only about this one step. "
    "Write in the user's language."
)
BRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "targets": {"type": "array", "items": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "where": {"type": "string"}, "what": {"type": "string"}},
            "required": ["path", "what"],
        }},
        "notes": {"type": "array", "items": {"type": "string"}},
        "remember": {"type": "array", "items": {
            "type": "object",
            "properties": {"topic": {"type": "string"}, "text": {"type": "string"},
                           "files": {"type": "array", "items": {"type": "string"}}},
            "required": ["topic", "text"],
        }},
    },
    "required": ["targets", "notes", "remember"],
}

# крок, що лише запускає/перевіряє (тести, команда) — брифу не треба; але «перевір і виправ…» — треба
_RUN_ONLY = re.compile(r"^\s*(запусти\w*|виконай\s+команд\w*|перевір\w*|протестуй\w*|прожени\w*|run|execute|test|check|"
                       r"verify)\b", re.I)
# крок «прочитай / вивчи …» — це вже розвідка (план координатора: спершу прочитати, потім правити); бриф для нього —
# зайві виклики моделі навіть якщо в меті кроку є дієслово зміни («прочитати X, щоб додати Y»)
_READ_STEP = re.compile(r"^\s*(прочита\w*|переглян\w*|вивч\w*|ознайом\w*|подивись|подивитис\w*|read|review|inspect|"
                        r"look|study)\b", re.I)
_EDIT = re.compile(r"\b(виправ\w*|змін\w*|дода\w*|створ\w*|напиш\w*|видал\w*|замін\w+|реаліз\w*|онов\w*|перейменуй\w*|"
                   r"перепиш\w*|встав\w*|прибер\w*|прибра\w*|рефактор\w*|fix|edit|change|create|write|implement|add|"
                   r"remove|delete|rename|refactor|update)\b", re.I)


def wants_brief(step_text: str) -> bool:
    """Бриф — для кроків, що змінюють код. Суто дослідницькі кроки й так ідуть субагенту (agent_loop.research_report),
    кроки «прочитай/вивчи …» самі є розвідкою, а кроки «запусти тести» розвідки не потребують."""
    t = step_text or ""
    if is_research_step(t) or _READ_STEP.match(t):
        return False
    return not _RUN_ONLY.match(t) or bool(_EDIT.search(t))


# ── Пам'ять дослідника: висновки з прив'язкою до відбитків файлів ──────────────────────────────────────────────
def _mem(root) -> Path:
    return memory_file(root, "researcher")


def load_findings(root) -> list[dict]:
    try:
        d = json.loads(_mem(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = d.get("findings") if isinstance(d, dict) else None
    return [f for f in items or [] if isinstance(f, dict) and f.get("topic") and f.get("text")]


def _save(root, items: list[dict]) -> None:
    f = _mem(root)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"findings": items}, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(f)
    except OSError:
        pass                                                    # пам'ять допоміжна — крок не валимо


def _rel(root, path: str) -> str:
    p = str(path or "").strip().strip("`'\"").replace("\\", "/")
    r = str(Path(root).resolve()).replace("\\", "/").rstrip("/") + "/"
    if p.lower().startswith(r.lower()):
        p = p[len(r):]
    while p.startswith("./"):
        p = p[2:]
    return p.split(":")[0] if re.match(r"^[^:]+:\d", p) else p   # «a.py:12» → «a.py»


def remember(root, items: list[dict]) -> int:
    """Записати нові висновки. Той самий заголовок (topic) — заміна старого висновку свіжим. Файли — лише наявні в
    проєкті (з відбитками); вигадані шляхи відкидаються. -> скільки записано."""
    now = time.time()
    found = load_findings(root)
    n = 0
    for it in items or []:
        topic = " ".join(str(it.get("topic") or "").split())[:80]
        text = mask_long(" ".join(str(it.get("text") or "").split()))[:400]
        if not topic or not text:
            continue
        rels = list(dict.fromkeys(r for r in (_rel(root, f) for f in it.get("files") or []) if r))[:6]
        fps = {r: fp for r, fp in projectmap.fingerprints(root, rels).items() if fp} if rels else {}
        if rels and not fps:
            continue                                            # про файли, яких нема, — не пам'ятаємо
        key = topic.lower()
        found = [f for f in found if f["topic"].lower() != key and f["text"] != text]
        found.append({"topic": topic, "text": text, "files": fps, "ts": now, "used": now})
        n += 1
    found.sort(key=lambda f: f.get("used", 0), reverse=True)
    _save(root, found[:MEM_MAX])
    return n


def freshness(root, finding: dict) -> str:
    """'✓' — усі файли висновку не змінились; інакше «⚠ змінено: a.py» / «⚠ видалено: b.py»."""
    files = finding.get("files") or {}
    if not files:
        return "✓"
    cur = projectmap.fingerprints(root, list(files))
    gone = [r for r, fp in cur.items() if fp is None]
    changed = [r for r, fp in cur.items() if fp is not None and fp != files[r]]
    parts = ([f"змінено: {', '.join(changed)}"] if changed else []) + ([f"видалено: {', '.join(gone)}"] if gone else [])
    return "⚠ " + "; ".join(parts) if parts else "✓"


_WORD = re.compile(r"\w{4,}", re.U)
_STOP = {"файл", "функц", "метод", "класу", "класс", "треба", "потрі", "цього", "якщо", "щоби", "кроку", "задач",
         "проєк", "проек", "about", "which", "should", "where", "there", "that", "this", "with", "from", "have"}


def _stems(text: str) -> set[str]:
    return {w[:5] for w in _WORD.findall((text or "").lower())} - _STOP


def relevant(root, query: str, k: int = MEM_PICK) -> list[tuple[dict, str]]:
    """Висновки, що стосуються запиту (спільні основи слів; згадані в запиті файли важать більше). -> [(висновок,
    свіжість)]. Обраним оновлюємо «used» — витісняються ті, що давно не знадобились."""
    found = load_findings(root)
    if not found:
        return []
    q, ql = _stems(query), (query or "").lower()
    scored = []
    for f in found:
        s = len(q & _stems(f["topic"] + " " + f["text"] + " " + " ".join(f.get("files") or {})))
        s += sum(3 for r in f.get("files") or {} if Path(r).name.lower() in ql)
        if s:
            scored.append((s, f.get("used", 0), f))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    picked = [f for _s, _u, f in scored[:k]]
    if picked:
        now, ids = time.time(), {id(f) for f in picked}
        for f in found:
            if id(f) in ids:
                f["used"] = now
        _save(root, found)
    return [(f, freshness(root, f)) for f in picked]


def render_memory(items: list[tuple[dict, str]]) -> str:
    if not items:
        return ""
    lines = ["Твоя пам'ять про цей проєкт (висновки з минулих задач; ✓ — файли відтоді не змінювались, ⚠ — змінились):"]
    used = len(lines[0])
    for f, fresh in items:
        files = ", ".join(f.get("files") or {})
        line = f"{fresh} [{f['topic']}] {f['text']}" + (f" (файли: {files})" if files else "")
        if used + len(line) > MEM_CHARS:
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


# ── Бриф ──────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Brief:
    targets: list = field(default_factory=list)       # [{path, where, what}]
    notes: list = field(default_factory=list)
    remembered: int = 0                               # скільки нових висновків записано в пам'ять
    memory_used: int = 0                              # скільки висновків із пам'яті бачив дослідник
    reads: int = 0                                    # дій читання за цей бриф
    fallback: str = ""                                # текстовий висновок, якщо JSON-брифу нема

    def empty(self) -> bool:
        return not self.targets and not self.notes and not self.fallback

    def executor_block(self) -> str:
        """Блок у контекст виконавця (наприкінці — змінна частина, кеш префікса не страждає)."""
        if self.empty():
            return ""
        out = ["\n\nБРИФ ДОСЛІДНИКА для цього кроку (він уже вивчив код: почни з цих місць, а не з розвідки; перед "
               "правкою прочитай точні рядки — replace_in_file потребує дослівного тексту; якщо бриф неточний або "
               "чогось бракує — дочитай сам):"]
        for t in self.targets[:8]:
            where = f" — {t['where']}" if t.get("where") else ""
            out.append(f"- {t['path']}{where}: {t['what']}")
        if self.notes:
            out.append("Обмеження й факти: " + "; ".join(self.notes[:8]))
        if not self.targets and not self.notes:
            out.append(self.fallback)
        return "\n".join(out)

    def chat_md(self, step_id: int) -> str:
        head = f"🔎 **Дослідник: бриф для кроку #{step_id}**"
        meta = [f"дій читання: {self.reads}"]
        if self.memory_used:
            meta.append(f"з пам'яті проєкту: {self.memory_used}")
        if self.remembered:
            meta.append(f"запам'ятав нового: {self.remembered}")
        lines = [f"{head} ({', '.join(meta)})"]
        for t in self.targets[:6]:
            where = f" ({t['where'][:80]})" if t.get("where") else ""
            lines.append(f"- `{t['path']}`{where}: {t['what'][:200]}")
        if not self.targets and self.fallback:
            lines.append(self.fallback[:400])
        return "\n".join(lines)


def parse_brief(content: str, root) -> tuple[Brief, list]:
    try:
        d = json.loads(content or "")
        d = d if isinstance(d, dict) else {}
    except (ValueError, TypeError):
        d = {}
    targets = []
    for t in d.get("targets") or []:
        if not isinstance(t, dict):
            continue
        path, what = _rel(root, t.get("path") or ""), " ".join(str(t.get("what") or "").split())
        if path and what:
            targets.append({"path": path, "where": " ".join(str(t.get("where") or "").split())[:200],
                            "what": mask_long(what)[:500]})
    notes = [mask_long(" ".join(str(n).split()))[:300] for n in d.get("notes") or [] if str(n).strip()][:10]
    rem = [r for r in d.get("remember") or [] if isinstance(r, dict)][:6]
    return Brief(targets=targets[:10], notes=notes), rem


def build_prompt(task: str, plan_text: str, step_text: str, pmap: str, memory: str) -> str:
    parts = []
    if pmap:
        parts.append(pmap)
    if memory:
        parts.append(memory)
    parts.append(f"Задача користувача:\n{task}")
    if plan_text:
        parts.append(f"План координатора (для орієнтації):\n{plan_text[:3000]}")
    parts.append(f"КРОК, для якого потрібен бриф:\n{step_text}")
    return "\n\n".join(parts)


async def brief(ui, client, *, root, task: str, plan_text: str, step_text: str, extra_roots=()) -> Brief | None:
    """Скласти бриф для кроку. None — брифу не буде (порожній проєкт, немає клієнта, збій)."""
    if client is None or not root or not Path(root).is_dir():
        return None
    pmap = await asyncio.to_thread(projectmap.context_block, root)
    if not pmap:
        return None                                               # порожній проєкт — розвідувати нічого
    # шапка карти радить project_note — у дослідника такого тула нема (живий прогін: марний виклик на кожен бриф)
    pmap = pmap.replace(projectmap.HEADER, MAP_HEADER)
    mem = await asyncio.to_thread(relevant, root, f"{task}\n{step_text}")
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": build_prompt(task, plan_text, step_text, pmap, render_memory(mem))}]
    ctx = ToolContext(root=Path(root), permissions={"edits": "off", "shell": "off"}, client=client,
                      extra_roots=[Path(x) for x in extra_roots])
    cfg = LoopConfig(max_iters=MAX_ITERS, nudge=False, summarize=False, finalize_on_stuck=True, finalize_text=FINALIZE,
                     compact_keep=4, compact_head=400)
    hooks = ExpertHooks(ui.loop_hooks())
    res = await run_loop(messages, registry=default_registry().subset(TOOLS), ctx=ctx, client=client, hooks=hooks,
                         cfg=cfg)
    if hooks.should_stop():
        return None                                               # користувач зупинив — бриф уже не потрібен
    vmsgs = messages + ([{"role": "assistant", "content": res.final}] if res.final else []) \
        + [{"role": "user", "content": BRIEF_ASK}]
    try:
        msg = await asyncio.to_thread(lambda: client.chat(vmsgs, profile=config.EXECUTOR, fmt=BRIEF_SCHEMA))
        content = (msg or {}).get("content") or ""
    except Exception as e:                                         # noqa: BLE001 — бриф не має валити крок
        logs.get("agent").warning("бриф дослідника не отримано: %s", e)
        content = ""
    b, rem = parse_brief(content, root)
    if not b.targets and not b.notes and (res.final or "").strip():
        b.fallback = mask_long(res.final.strip())[:1500]
    b.reads, b.memory_used = len(res.actions), len(mem)
    if rem:
        b.remembered = await asyncio.to_thread(remember, root, rem)
    return b
