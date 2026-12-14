"""Незалежний критик — мультиагентний режим (docs/uk/MULTIAGENT_PLAN.md, етап 1).

Звичайна звірка (PlanRunner.verify) читає самозвіти виконавців і нічого не запускає: якщо виконавець помилково вирішив,
що все працює, звірка теж так вирішить. Критик незалежний:
  * за інформацією — отримує лише завдання користувача й diff змін, зібраний КОДОМ (за бекапами файлів), а не звіти чи
    журнали інших агентів;
  * за фактами — синтаксис змінених .py перевіряє код; далі критик сам читає код і, якщо дозволено, запускає перевірки
    (тести, імпорт модуля, команду з AGENT.md);
  * за правами — лише читання й запуск, без запису;
  * вердикт — JSON-схемою; проблема без доказу (команда → вивід або файл:рядок із цитатою) не рахується.
Запуск коду — під окремим дозволом «дозволити / запитувати / заборонити» (не той самий, що «консоль» виконавця): проєкти
можуть працювати з телефонами, API, базами. Схвалені й успішні команди критик пам'ятає для проєкту (пам'ять експерта),
тож у режимі «запитувати» питає лише нові.
"""
from __future__ import annotations

import asyncio
import json
import platform
from dataclasses import dataclass, field
from pathlib import Path

from . import activity, config, logs
from . import tools as T
from .experts import ExpertHooks, memory_file
from .orchestration import syntax_report
from .project import load_project_doc
from .shell_guard import classify, is_read_command
from .steploop import LoopConfig, run_loop
from .toolkit import ToolContext, default_registry

RUN_MODES = ("allow", "ask", "deny")       # запуск коду критиком: дозволити / запитувати / заборонити
MAX_ROUNDS = 3                             # перевірок критиком на один план (між ними — кроки-виправлення координатора)
MAX_ITERS = 20                             # дій критика за одну перевірку (далі — висновок зі зібраного)
DIFF_PER_FILE = 8000                       # символів diff на файл у промпті (решту критик дочитає read_file)
DIFF_TOTAL = 40000
MEM_MAX = 30                               # скільки команд пам'ятаємо на проєкт
CRITIC_TOOLS = ("read_file", "search", "list_dir", "view_image")

SYSTEM = (
    "You are an independent CRITIC (QA reviewer) in a coding team. Other agents have just changed a project to fulfil "
    "the user's task. You did NOT see their work or reports - only the task and the diff of their changes. Check "
    "independently whether the result (1) is valid and runs/imports without errors, (2) actually does what the user "
    "asked, (3) does not break existing behaviour or obviously introduce errors. "
    "Work from evidence: read the changed code and the code that calls it (search, read_file); if running commands is "
    "allowed, run CHEAP checks - existing tests for the touched code, importing the changed module, a check command "
    "from the project docs - and read their output. Every turn costs time: when you know several files to read or "
    "independent checks to run, call the tools for all of them in ONE turn (several tool calls in a single reply). "
    "Never edit files. Do NOT run commands with real side effects "
    "(sending messages, payments, account registration, writing to databases, controlling devices or phones) unless "
    "the project docs name them as the way to check. If a check must write files (a test database, output), put them "
    "in a fresh temporary directory (e.g. Python's tempfile) - never into the project's own data or a fixed path like "
    "/tmp - and do not leave them behind. "
    "For VISUAL results (3D models, renders, images, UI) do not judge from code alone: look at the result - render or "
    "screenshot it with the available tools and open it with view_image, together with the reference if there is one. "
    "Compare ONE property at a time (silhouette, proportions, colours, small details) and zoom into parts with region. "
    "Report only problems you can PROVE: a command and its output, or file:line with the quoted code and why it is "
    "wrong (for a visual problem: the image path, region and what exactly differs). No style preferences, no hypothetical issues. When done, write your findings briefly WITHOUT tool calls; "
    "the verdict will be requested as JSON afterwards. Answer in the user's language."
)
FINALIZE = ("Досить перевірок. Коротко підсумуй, що саме перевірено (якими командами/файлами) і які проблеми ДОВЕДЕНО "
            "(з доказами). Не викликай інструменти.")
VERDICT_ASK = (
    "Now give the verdict as JSON: ok (true only if there is no proven critical/major problem), summary (1-2 sentences "
    "in the user's language), checks (what you actually checked and how: commands with their result, files read), "
    "problems (each: severity critical|major|minor, where (file:line or command), problem, evidence (the command output "
    "or quoted code that proves it), fix (a concrete suggestion)). A problem without evidence must not be listed."
)
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean"},
        "summary": {"type": "string"},
        "checks": {"type": "array", "items": {"type": "string"}},
        "problems": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
                "where": {"type": "string"},
                "problem": {"type": "string"},
                "evidence": {"type": "string"},
                "fix": {"type": "string"},
            },
            "required": ["problem", "evidence"],
        }},
    },
    "required": ["ok", "summary", "problems"],
}
POLICY = {
    "allow": "запуск команд ДОЗВОЛЕНО (небезпечні — лише з підтвердженням користувача); запускай лише потрібні дешеві перевірки",
    "ask": ("кожен НОВИЙ запуск команди потребує підтвердження користувача (уже схвалені чи успішні раніше команди — без "
            "питань); запускай лише справді потрібні перевірки, читальні команди (git diff, ls…) — без питань"),
    "deny": "запуск команд ЗАБОРОНЕНО — перевіряй лише читанням коду (read_file, search); у вердикті вкажи, що запуску не було",
}
DENY_TEXT = ("запуск команд критику заборонено налаштуванням «запуск коду критиком: заборонити». Перевіряй читанням коду "
             "(read_file, search) і вкажи у вердикті, що запуску не було.")


# ── Пам'ять критика на рівні проєкту: які команди перевірки користувач схвалив і які спрацювали ──────────────────
def _mem_file(root) -> Path:
    return memory_file(root, "critic")


def load_memory(root) -> dict:
    try:
        d = json.loads(_mem_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return {"approved": [str(c) for c in d.get("approved") or []], "worked": [str(c) for c in d.get("worked") or []]}


def remember(root, cmd: str, kind: str) -> None:
    """kind: approved (користувач дозволив) | worked (виконалась без помилки)."""
    cmd = (cmd or "").strip()
    if not cmd or kind not in ("approved", "worked"):
        return
    m = load_memory(root)
    m[kind] = ([c for c in m[kind] if c != cmd] + [cmd])[-MEM_MAX:]
    f = _mem_file(root)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


# ── Що змінено: diff, зібраний кодом (стан до першої правки плану → зараз) ─────────────────────────────────────
def changes_since(root, files: list[str], since_ts: float) -> str:
    """Diff змінених файлів відносно стану ДО першої правки після since_ts (бекап, який робить кожен запис Ігоря).
    Немає бекапу → файл створено з нуля. Великі diff обрізаються з підказкою дочитати файл."""
    root = Path(root)
    since_ns = int(since_ts * 1e9)
    parts, used, left = [], 0, []
    for rel in dict.fromkeys(files):
        p = Path(rel) if Path(rel).is_absolute() else root / rel
        cur = T.text_for_model(T.read_file(p)) if p.is_file() else ""
        bak = T.first_backup_since(p, since_ns)
        orig = T.text_for_model(T.read_file(bak)) if bak else ""
        label = " (видалено)" if not p.is_file() else ("" if bak else " (новий файл)")
        d = T.unified_diff(orig, cur, rel)
        if not d:
            continue
        if len(d) > DIFF_PER_FILE:
            d = d[:DIFF_PER_FILE] + f"\n…(diff обрізано: {len(d)} симв.; повний файл — read_file('{rel}'))"
        if used + len(d) > DIFF_TOTAL:
            left.append(rel)
            continue
        parts.append(f"### {rel}{label}\n{d}")
        used += len(d)
    if left:
        parts.append("Diff не вмістився для: " + ", ".join(left) + " — читай ці файли сам (read_file).")
    return "\n\n".join(parts) or "(змін у вмісті файлів не видно)"


# ── Дозвіл на запуск ─────────────────────────────────────────────────────────────────────────────────────────
def _mcp_names() -> list[str]:
    try:
        from .mcp_client import mcp_tool_names
        return mcp_tool_names()
    except Exception:                                   # noqa: BLE001 — без MCP критик працює як раніше
        return []


def make_gate(mode: str, root, confirm):
    """async gate(name, args) -> текст відмови | None (дозволено). confirm(text) -> bool — діалог користувача."""
    mem = load_memory(root)
    known = set(mem["approved"]) | set(mem["worked"])

    async def gate(name: str, args: dict) -> str | None:
        if name.startswith("mcp__"):                     # дія в зовнішній програмі (напр. Blender): як команда
            if mode == "deny":
                return DENY_TEXT
            if mode == "allow" or await confirm(f"🧪 Критик хоче викликати {name}:\n{str(args)[:800]}"):
                return None
            return f"користувач не дозволив {name}. Перевір інакше і вкажи у вердикті, що цю перевірку не виконано."
        if name != "run_shell":
            return None
        cmd = str((args or {}).get("command") or "").strip()
        if mode == "deny":
            return DENY_TEXT
        danger = classify(cmd) == "danger"
        if not danger and (mode == "allow" or is_read_command(cmd) or cmd in known):
            return None
        head = "⚠ Критик хоче виконати НЕБЕЗПЕЧНУ команду:\n" if danger else "🧪 Критик хоче виконати команду для перевірки:\n"
        if await confirm(head + cmd):
            if not danger:
                remember(root, cmd, "approved")
                known.add(cmd)
            return None
        return (f"користувач не дозволив виконати: {cmd}. Перевір інакше (читанням коду) і вкажи у вердикті, що цю "
                "перевірку не виконано.")
    return gate


# ── Вердикт ─────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Verdict:
    ok: bool
    summary: str = ""
    checks: list = field(default_factory=list)
    problems: list = field(default_factory=list)       # [{severity, where, problem, evidence, fix}]
    ran: list = field(default_factory=list)            # команди, які критик фактично виконав (зібрано кодом)
    inconclusive: bool = False                         # вердикт не отримано (збій/нерозбірлива відповідь моделі)

    def blocking(self) -> list:
        return [p for p in self.problems if p.get("severity") in ("critical", "major")]

    def brief(self) -> str:
        if self.inconclusive:
            return "вердикт не отримано"
        if self.ok:
            return "ок" + (f" ({len(self.problems)} дрібних зауважень)" if self.problems else "")
        return f"{len(self.blocking())} проблем: " + "; ".join(p["problem"][:80] for p in self.blocking()[:3])

    def report_md(self) -> str:
        if self.inconclusive:
            head = "🧪 **Критик не дав вердикту** — перевірку не завершено."
        elif self.ok:
            head = "🧪 **Критик: перевірку пройдено.**"
        else:
            head = f"🧪 **Критик знайшов проблеми ({len(self.blocking())}).**"
        lines = [head]
        if self.summary:
            lines.append(self.summary)
        checks = self.checks or ([f"виконано: {c}" for c in self.ran] if self.ran else [])
        if checks:
            lines.append("Перевірено: " + "; ".join(str(c)[:160] for c in checks[:6]))
        for p in self.problems[:8]:
            where = f" `{p['where']}`" if p.get("where") else ""
            lines.append(f"- **{p['severity']}**{where}: {p['problem']}\n  доказ: {p['evidence'][:300]}")
        return "\n\n".join(lines)

    def for_coordinator(self) -> str:
        out = [f"Вердикт критика: {self.summary}"]
        for i, p in enumerate(self.problems, 1):
            out.append(f"{i}. [{p['severity']}] {p.get('where') or ''}: {p['problem']}\n   доказ: {p['evidence'][:600]}\n"
                       f"   пропозиція: {p.get('fix') or '—'}")
        if self.ran:
            out.append("Критик виконував: " + "; ".join(self.ran[:8]))
        return "\n".join(out)


def parse_verdict(content: str, syntax_bad: list, ran: list[str]) -> Verdict:
    """Розібрати JSON-вердикт. Проблеми без доказу відкидаємо; синтаксичні помилки (знайдені кодом) — завжди critical.
    ok = немає доведених critical/major. Нерозбірлива відповідь → inconclusive (без кіл виправлень)."""
    try:
        d = json.loads(content or "")
        d = d if isinstance(d, dict) else {}
    except (ValueError, TypeError):
        d = {}
    problems = []
    for p in d.get("problems") or []:
        if not isinstance(p, dict):
            continue
        prob, ev = str(p.get("problem") or "").strip(), str(p.get("evidence") or "").strip()
        if not prob or not ev:
            continue                                    # без доказу не рахується
        sev = p.get("severity") if p.get("severity") in ("critical", "major", "minor") else "major"
        problems.append({"severity": sev, "where": str(p.get("where") or "").strip()[:200], "problem": prob[:500],
                         "evidence": ev[:800], "fix": str(p.get("fix") or "").strip()[:500]})
    for path, err in reversed(syntax_bad or []):
        problems.insert(0, {"severity": "critical", "where": path, "problem": "синтаксична помилка — файл не компілюється",
                            "evidence": err, "fix": "виправити синтаксис"})
    v = Verdict(ok=False, summary=str(d.get("summary") or "").strip()[:600],
                checks=[str(c).strip()[:300] for c in (d.get("checks") or []) if str(c).strip()][:10],
                problems=problems, ran=list(ran))
    v.inconclusive = not d and not syntax_bad
    v.ok = not v.blocking() and not v.inconclusive
    return v


def build_prompt(task: str, files: list[str], diff: str, syntax_bad: list, mode: str, memory: dict, doc: str) -> str:
    syn = ("синтаксис змінених .py — ПОМИЛКИ: " + "; ".join(f"{p}: {e}" for p, e in syntax_bad)) if syntax_bad else \
        "синтаксис змінених .py — ок (компілюються)"
    known = list(dict.fromkeys(memory.get("approved", []) + memory.get("worked", [])))
    parts = [f"Завдання користувача:\n{task}", f"Політика запуску: {POLICY.get(mode, POLICY['ask'])}",
             f"ОС: {platform.system()} (команди пиши для неї; тимчасові файли — через tempfile, а не /tmp)"]
    if doc:
        parts.append("Опис проєкту (AGENT.md; може містити, як його перевіряти):\n" + doc[:4000])
    if known and mode != "deny":
        parts.append("Команди перевірки, які вже спрацьовували чи були схвалені для цього проєкту:\n"
                     + "\n".join(f"- {c}" for c in known[-12:]))
    parts.append(f"Автоматична перевірка (код): {syn}")
    parts.append("Змінені файли: " + ", ".join(files))
    parts.append("Diff змін (стан до першої правки цього плану → зараз):\n" + diff)
    return "\n\n".join(parts)


def _succeeded(out: str) -> bool:
    return activity.result_ok(out) and "[код завершення:" not in (out or "") and not (out or "").startswith(
        ("користувач не дозволив", "запуск команд критику заборонено"))


async def review(ui, client, *, root, task: str, files: list[str], since_ts: float, mode: str = "ask",
                 extra_roots=()) -> Verdict:
    """Одна незалежна перевірка. ui — PlanUI (loop_hooks() для відображення дій, confirm() для дозволу на запуск)."""
    mode = mode if mode in RUN_MODES else "ask"
    files = list(dict.fromkeys(files))
    diff = await asyncio.to_thread(changes_since, root, files, since_ts)
    bad = await asyncio.to_thread(syntax_report, root, files)
    memory = load_memory(root)
    doc = (await asyncio.to_thread(load_project_doc, root)) or ""
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": build_prompt(task, files, diff, bad, mode, memory, doc)}]
    names = list(CRITIC_TOOLS) + ([] if mode == "deny" else ["run_shell", *_mcp_names()])
    ctx = ToolContext(root=Path(root), permissions={"edits": "off", "shell": "auto"}, client=client,
                      extra_roots=[Path(x) for x in extra_roots])
    hooks = ExpertHooks(ui.loop_hooks(), make_gate(mode, root, ui.confirm))
    cfg = LoopConfig(max_iters=MAX_ITERS, nudge=False, summarize=False, finalize_on_stuck=True, finalize_text=FINALIZE)
    res = await run_loop(messages, registry=default_registry().subset(names), ctx=ctx, client=client, hooks=hooks, cfg=cfg)
    ran = []
    for name, args, out in res.actions:
        if name == "run_shell":
            cmd = str((args or {}).get("command") or "").strip()
            if _succeeded(out):
                remember(root, cmd, "worked")
            if not out.startswith(("користувач не дозволив", "запуск команд критику заборонено")):
                ran.append(cmd)
    vmsgs = messages + ([{"role": "assistant", "content": res.final}] if res.final else []) \
        + [{"role": "user", "content": VERDICT_ASK}]
    try:
        msg = await asyncio.to_thread(lambda: client.chat(vmsgs, profile=config.EXECUTOR, fmt=VERDICT_SCHEMA))
        content = (msg or {}).get("content") or ""
    except Exception as e:                                          # noqa: BLE001 — вердикт не має валити план
        logs.get("agent").warning("вердикт критика не отримано: %s", e)
        content = ""
    return parse_verdict(content, bad, ran)
