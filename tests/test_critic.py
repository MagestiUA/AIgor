"""Незалежний критик (agent/critic.py): diff змін за бекапами, дозвіл на запуск (дозволити / запитувати / заборонити),
пам'ять критика для проєкту, вердикт із доказами, повна перевірка на скриптованій моделі. Усе — у тимчасових теках."""
import asyncio
import json
import tempfile
import time
from pathlib import Path

from agent import critic as C
from agent import limits, projectmap
from agent import session as S
from agent import tools as T
from agent.headless import HeadlessUI
from agent.toolkit import ToolContext

limits.FORCE = limits.production()


class Script:
    """Модель-скрипт: відповіді по черзі; запам'ятовує, що бачила (і чи були тули)."""
    def __init__(self, replies):
        self.replies, self.seen, self.last_stats = list(replies), [], {}

    def chat(self, messages, tools=None, profile=None, fmt=None):
        self.seen.append({"messages": [dict(m) for m in messages], "tools": [t["function"]["name"] for t in tools or []],
                          "fmt": fmt})
        return dict(self.replies.pop(0)) if self.replies else {"content": "кінець"}


def call(name, **args):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    real = T.BACKUP_ROOT, projectmap.STORE_DIR
    T.BACKUP_ROOT, projectmap.STORE_DIR = tmp / "backups", tmp / "projects"
    try:
        _main(tmp)
    finally:
        T.BACKUP_ROOT, projectmap.STORE_DIR = real
        limits.FORCE = None
    print("OK: critic — diff за бекапами, дозволи запуску, пам'ять проєкту, вердикт із доказами, незалежний контекст")


def _main(tmp: Path) -> None:
    root = tmp / "proj"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    t0 = time.time()
    time.sleep(0.01)
    # правка так, як її робить Ігорь: спершу бекап, потім запис; плюс новий файл (без бекапу)
    T.backup_file(root / "calc.py")
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (root / "test_calc.py").write_text("from calc import add\nassert add(2, 2) == 4\n", encoding="utf-8")
    diff = C.changes_since(root, ["calc.py", "test_calc.py"], t0)
    assert "-    return a + b" in diff and "+    return a - b" in diff, diff
    assert "### test_calc.py (новий файл)" in diff and "+assert add(2, 2) == 4" in diff
    # правки ДО старту плану в diff не потрапляють: бекап, зроблений раніше, не вважається станом «до плану»
    assert "(змін у вмісті файлів не видно)" in C.changes_since(root, ["нема.py"], t0)

    # дозвіл на запуск
    asks: list[str] = []

    def confirm_with(answer):
        async def confirm(text):
            asks.append(text)
            return answer
        return confirm

    def gate(mode, answer=False):
        return C.make_gate(mode, root, confirm_with(answer))

    run = lambda g, cmd: asyncio.run(g("run_shell", {"command": cmd}))           # noqa: E731
    assert run(gate("deny"), "git status") == C.DENY_TEXT                       # заборонено навіть читальне
    assert asyncio.run(gate("deny")("read_file", {"path": "calc.py"})) is None  # читати можна завжди
    assert run(gate("allow"), "python -m pytest -q") is None and not asks       # дозволено — без питань
    assert run(gate("allow"), "rm -rf C:\\") is not None and asks               # небезпечне — питаємо навіть у allow
    asks.clear()
    assert run(gate("ask"), "git diff") is None and not asks                    # читальна команда — без питань
    assert "не дозволив" in run(gate("ask", False), "python test_calc.py") and len(asks) == 1
    assert run(gate("ask", True), "python test_calc.py") is None                # схвалено → запам'ятали для проєкту
    assert "python test_calc.py" in C.load_memory(root)["approved"]
    asks.clear()
    assert run(gate("ask"), "python test_calc.py") is None and not asks         # наступного разу — без питань

    # вердикт: проблема без доказу не рахується; лише minor → ок; синтаксис від коду → critical; сміття → inconclusive
    v = C.parse_verdict(json.dumps({"ok": False, "summary": "s", "problems": [
        {"severity": "major", "problem": "без доказу", "evidence": ""},
        {"severity": "minor", "problem": "назва", "evidence": "calc.py:1 def add"}]}), [], [])
    assert v.ok and len(v.problems) == 1 and not v.blocking()
    v = C.parse_verdict(json.dumps({"ok": True, "summary": "ок", "problems": []}), [("calc.py", "invalid syntax (рядок 2)")], [])
    assert not v.ok and v.problems[0]["severity"] == "critical" and "компілюється" in v.problems[0]["problem"]
    v = C.parse_verdict("не json", [], [])
    assert v.inconclusive and not v.ok and "не дав вердикту" in v.report_md()
    v = C.parse_verdict(json.dumps({"ok": False, "summary": "add віднімає", "problems": [
        {"severity": "critical", "where": "calc.py:2", "problem": "add повертає різницю",
         "evidence": "return a - b", "fix": "return a + b"}]}), [], ["python test_calc.py"])
    assert not v.ok and "calc.py:2" in v.report_md() and v.report_md().startswith("🧪")
    assert "пропозиція: return a + b" in v.for_coordinator() and "python test_calc.py" in v.for_coordinator()

    # повна перевірка, режим «заборонити»: тільки тули читання; критик бачить завдання й diff, а не звіти виконавців
    ctx = ToolContext(root=root)
    model = Script([call("read_file", path="calc.py"),
                    {"content": "add повертає a - b замість суми."},
                    {"content": json.dumps({"ok": False, "summary": "Функція add віднімає.", "checks": ["прочитав calc.py"],
                                            "problems": [{"severity": "critical", "where": "calc.py:2",
                                                          "problem": "add повертає різницю", "evidence": "return a - b",
                                                          "fix": "return a + b"}]})}])
    ui = HeadlessUI(ctx, model, echo=None)
    v = asyncio.run(C.review(ui, model, root=root, task="Додай функцію додавання add", files=["calc.py", "test_calc.py"],
                             since_ts=t0, mode="deny"))
    assert not v.ok and v.blocking()[0]["where"] == "calc.py:2", v
    first = model.seen[0]
    assert set(first["tools"]) == {"read_file", "search", "list_dir", "view_image"}, first["tools"]          # без run_shell
    prompt = first["messages"][1]["content"]
    assert "Додай функцію додавання add" in prompt and "+    return a - b" in prompt and "ЗАБОРОНЕНО" in prompt
    assert "Крок виконано" not in prompt and "звіт" not in prompt.lower()                       # незалежність
    assert model.seen[-1]["fmt"] == C.VERDICT_SCHEMA and not ui.confirms

    # режим «запитувати» без людини (headless): новий запуск відхилено, критик перевіряє читанням
    model = Script([call("run_shell", command="python -c \"print(42)\""),
                    {"content": "Запуск не дозволили, перевірив читанням."},
                    {"content": json.dumps({"ok": True, "summary": "ок", "problems": []})}])
    ui = HeadlessUI(ctx, model, echo=None, confirm_answer=False)
    v = asyncio.run(C.review(ui, model, root=root, task="t", files=["calc.py"], since_ts=t0, mode="ask"))
    assert v.ok and ui.confirms and v.ran == [], (v, ui.confirms)
    tool_res = [m["content"] for m in model.seen[1]["messages"] if m["role"] == "tool"]
    assert tool_res and "не дозволив" in tool_res[0]

    # режим «дозволити»: команда справді виконується; успішна — у пам'ять «worked»
    model = Script([call("run_shell", command="python -c \"print(42)\""),
                    {"content": "42 — працює."},
                    {"content": json.dumps({"ok": True, "summary": "запускається", "problems": []})}])
    ui = HeadlessUI(ctx, model, echo=None)
    v = asyncio.run(C.review(ui, model, root=root, task="t", files=["calc.py"], since_ts=t0, mode="allow"))
    assert v.ok and v.ran == ['python -c "print(42)"'], v.ran
    assert 'python -c "print(42)"' in C.load_memory(root)["worked"]
    assert "42" in [m["content"] for m in model.seen[1]["messages"] if m["role"] == "tool"][0]

    # налаштування сесії: за замовчуванням режим вимкнено, критик «запитувати»; старі сесії читаються
    s = S.Session(id="x", title="t", project_root="r")
    assert s.multiagent is False and s.critic_run == "ask"
    d = tmp / "sessions"
    S.save_session(s, base=d)
    raw = json.loads((d / "x.json").read_text(encoding="utf-8"))
    raw.pop("multiagent")
    raw.pop("critic_run")
    (d / "x.json").write_text(json.dumps(raw), encoding="utf-8")
    old = S.load_session("x", base=d)
    assert old.multiagent is False and old.critic_run == "ask"


if __name__ == "__main__":
    main()
