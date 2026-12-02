"""Дослідник із пам'яттю проєкту (agent/researcher.py): які кроки отримують бриф, пам'ять із відбитками файлів
(✓ свіже / ⚠ змінено / ⚠ видалено), вибір релевантного, витіснення, повний бриф на скриптованій моделі й те, що
наступна задача бачить пам'ять попередньої. Усе — у тимчасових теках."""
import asyncio
import json
import tempfile
from pathlib import Path

from agent import limits, projectmap
from agent import researcher as R
from agent.headless import HeadlessUI
from agent.toolkit import ToolContext

limits.FORCE = limits.production()


class Script:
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
    real = projectmap.STORE_DIR
    projectmap.STORE_DIR = tmp / "projects"              # профіль користувача не чіпаємо
    try:
        _main(tmp)
    finally:
        projectmap.STORE_DIR = real
        projectmap.invalidate()
        limits.FORCE = None
    print("OK: researcher — які кроки з брифом, пам'ять із відбитками (✓/⚠), релевантність, витіснення, бриф, "
          "пам'ять між задачами")


def _main(tmp: Path) -> None:
    # які кроки отримують бриф
    assert R.wants_brief("Додай у calc.py функцію div(a, b)")
    assert R.wants_brief("Реалізувати клас Parser у parser.py")
    assert R.wants_brief("Перевір і виправ обробку нуля в calc.py")         # «перевір», але зі зміною
    assert not R.wants_brief("Запусти тести python test_calc.py")
    assert not R.wants_brief("Перевір, що тести проходять")
    assert not R.wants_brief("Знайди, де визначено функцію parse")             # дослідницький — субагенту
    # крок читання (живий прогін на H100: план починався з «Прочитати …, щоб …додати») — сам є розвідкою
    assert not R.wants_brief("Прочитати inventory/storage.py, inventory/cli.py, щоб зрозуміти, як додати remove")
    assert not R.wants_brief("Переглянь tests/test_storage.py")

    root = tmp / "proj"
    root.mkdir()
    (root / "calc.py").write_text('"""Калькулятор."""\n\n\ndef add(a, b):\n    return a + b\n', encoding="utf-8")
    (root / "main.py").write_text("from calc import add\nprint(add(1, 2))\n", encoding="utf-8")

    # пам'ять: висновок про наявні файли — з відбитками; про вигадані — не пам'ятаємо; той самий заголовок — заміна
    n = R.remember(root, [{"topic": "Арифметика", "text": "Функції калькулятора лежать у calc.py, main.py їх викликає.",
                           "files": ["calc.py", str(root / "main.py")]},
                          {"topic": "Вигадане", "text": "Модуль у nope.py.", "files": ["nope.py"]},
                          {"topic": "Тести", "text": "Тестів у проєкті поки нема.", "files": []}])
    assert n == 2, n
    mem = R.load_findings(root)
    arith = next(f for f in mem if f["topic"] == "Арифметика")
    assert set(arith["files"]) == {"calc.py", "main.py"} and all(len(fp) == 16 for fp in arith["files"].values())
    R.remember(root, [{"topic": "арифметика", "text": "Функції калькулятора — у calc.py.", "files": ["calc.py"]}])
    mem = R.load_findings(root)
    assert [f["text"] for f in mem if f["topic"].lower() == "арифметика"] == ["Функції калькулятора — у calc.py."]

    # релевантність: спільні основи слів або згаданий файл; нерелевантне — не показуємо
    hits = R.relevant(root, "Додай у calc.py функцію ділення")
    assert hits and hits[0][0]["topic"].lower() == "арифметика" and hits[0][1] == "✓", hits
    assert R.relevant(root, "налаштуй логування в сервері") == []
    # свіжість: змінили файл → ⚠ змінено; видалили → ⚠ видалено
    (root / "calc.py").write_text('"""Калькулятор."""\n\n\ndef add(a, b):\n    return a + b + 0\n', encoding="utf-8")
    arith = next(f for f in R.load_findings(root) if f["topic"].lower() == "арифметика")
    assert R.freshness(root, arith) == "⚠ змінено: calc.py", R.freshness(root, arith)
    assert R.freshness(root, next(f for f in R.load_findings(root) if f["topic"] == "Тести")) == "✓"   # без файлів
    (root / "gone.py").write_text("x = 1\n", encoding="utf-8")
    R.remember(root, [{"topic": "Тимчасове", "text": "x у gone.py.", "files": ["gone.py"]}])
    (root / "gone.py").unlink()
    gone = next(f for f in R.load_findings(root) if f["topic"] == "Тимчасове")
    assert R.freshness(root, gone) == "⚠ видалено: gone.py"
    block = R.render_memory(R.relevant(root, "калькулятор calc.py"))
    assert "⚠ змінено: calc.py [арифметика]" in block, block

    # витіснення: не більше MEM_MAX висновків, лишаються ті, що знадобились нещодавно
    R.remember(root, [{"topic": f"t{i}", "text": f"факт {i}", "files": []} for i in range(R.MEM_MAX + 5)])
    assert len(R.load_findings(root)) == R.MEM_MAX

    # ── повний бриф на скриптованій моделі ──
    proj = tmp / "p2"
    proj.mkdir()
    (proj / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (proj / "test_calc.py").write_text("from calc import add\nassert add(2, 2) == 4\n", encoding="utf-8")
    ctx = ToolContext(root=proj)
    brief_json = {"targets": [{"path": str(proj / "calc.py"), "where": "після def add, рядок 3",
                               "what": "додати def div(a, b) з ValueError при b == 0"}],
                  "notes": ["тести — простий скрипт test_calc.py з assert"],
                  "remember": [{"topic": "Структура калькулятора", "text": "Усі операції — у calc.py; тести в "
                                "test_calc.py (assert, без pytest).", "files": ["calc.py", "test_calc.py"]}]}
    model = Script([call("search", pattern="def add"),
                    {"content": "add у calc.py:1; тести в test_calc.py."},
                    {"content": json.dumps(brief_json, ensure_ascii=False)}])
    ui = HeadlessUI(ctx, model, echo=None)
    b = asyncio.run(R.brief(ui, model, root=proj, task="Додай ділення", plan_text="План: #1 додати div",
                            step_text="Додай у calc.py функцію div(a, b)"))
    assert b and b.targets[0]["path"] == "calc.py" and b.reads == 1 and b.remembered == 1, b
    assert set(model.seen[0]["tools"]) == {"read_file", "search", "list_dir"}, model.seen[0]["tools"]
    prompt = model.seen[0]["messages"][1]["content"]
    assert "Карта проєкту" in prompt and "Додай ділення" in prompt and "КРОК, для якого потрібен бриф" in prompt
    assert "Твоя пам'ять" not in prompt                                         # перша задача — пам'яті ще нема
    assert "project_note" not in prompt                                         # тула нема — і порад про нього нема
    assert model.seen[-1]["fmt"] == R.BRIEF_SCHEMA
    blk = b.executor_block()
    assert "БРИФ ДОСЛІДНИКА" in blk and "- calc.py — після def add, рядок 3: додати def div" in blk
    assert "Обмеження й факти: тести — простий скрипт" in blk
    assert b.chat_md(1).startswith("🔎 **Дослідник: бриф для кроку #1** (дій читання: 1, запам'ятав нового: 1)")

    # наступна задача в тому самому проєкті: дослідник бачить свою пам'ять (✓), а після зміни файлу — ⚠
    model = Script([{"content": "Усе відомо з пам'яті."},
                    {"content": json.dumps({"targets": [{"path": "calc.py", "what": "додати mul"}], "notes": [],
                                            "remember": []})}])
    b = asyncio.run(R.brief(HeadlessUI(ctx, model, echo=None), model, root=proj, task="Додай множення",
                            plan_text="", step_text="Додай у calc.py функцію mul"))
    prompt = model.seen[0]["messages"][1]["content"]
    assert "✓ [Структура калькулятора]" in prompt and b.memory_used == 1 and b.reads == 0, prompt[-600:]
    (proj / "calc.py").write_text("def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n",
                                  encoding="utf-8")
    model = Script([{"content": "ок"}, {"content": "{}"}])
    asyncio.run(R.brief(HeadlessUI(ctx, model, echo=None), model, root=proj, task="Додай віднімання",
                        plan_text="", step_text="Додай у calc.py функцію sub"))
    assert "⚠ змінено: calc.py [Структура калькулятора]" in model.seen[0]["messages"][1]["content"]

    # нерозбірливий JSON → бриф із текстового висновку; порожній проєкт / без моделі → брифу нема
    model = Script([{"content": "Міняти треба calc.py, функцію add."}, {"content": "не json"}])
    b = asyncio.run(R.brief(HeadlessUI(ctx, model, echo=None), model, root=proj, task="t", plan_text="",
                            step_text="Виправ add"))
    assert not b.targets and "calc.py, функцію add" in b.executor_block()
    empty = tmp / "empty"
    empty.mkdir()
    assert asyncio.run(R.brief(HeadlessUI(ctx, model, echo=None), Script([]), root=empty, task="t", plan_text="",
                               step_text="Створи main.py")) is None
    assert asyncio.run(R.brief(HeadlessUI(ctx, None, echo=None), None, root=proj, task="t", plan_text="",
                               step_text="Додай x")) is None


if __name__ == "__main__":
    main()
