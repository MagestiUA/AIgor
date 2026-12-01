"""Спільне для експертів мультиагентного режиму (критик, дослідник; docs/uk/MULTIAGENT_PLAN.md).

Експерт = окремий «чат» зі своїм вузьким контекстом і своєю пам'яттю:
  * пам'ять на рівні ПРОЄКТУ — `~/.local-code-agent/projects/<ключ>/experts/<роль>.json` (поруч із картою проєкту,
    у профілі користувача, а не в теці проєкту: там може бути прод-код під git);
  * цикл — те саме ядро (agent.steploop) з хуками середовища (картки активності в UI / журнал без UI), але без
    коментарів користувача по ходу (вони для координатора) і без проміжних перевірок планувальника; опційно —
    «ворота» перед кожним тулом (дозвіл критика на запуск команд).
"""
from __future__ import annotations

from pathlib import Path

from . import projectmap
from .steploop import LoopHooks


def memory_file(root, role: str) -> Path:
    return projectmap.STORE_DIR / projectmap.project_key(root) / "experts" / f"{role}.json"


class ExpertHooks(LoopHooks):
    """Хуки середовища + (опційно) gate(name, args) -> текст відмови | None перед кожним тулом."""

    def __init__(self, base: LoopHooks, gate=None):
        super().__init__(stop_event=getattr(base, "stop_event", None))
        self.base, self.gate = base, gate

    def should_stop(self) -> bool:
        return self.base.should_stop()

    async def run(self, fn, *args):
        return await self.base.run(fn, *args)

    async def dispatch(self, registry, name, args, ctx):
        if self.gate is not None:
            refusal = await self.gate(name, args)
            if refusal:
                return refusal
        return await self.base.dispatch(registry, name, args, ctx)

    async def call_llm(self, client, messages, tools, profile):
        return await self.base.call_llm(client, messages, tools, profile)

    def live_messages(self) -> list[str]:
        return []

    async def before_llm(self, messages):
        return await self.base.before_llm(messages)

    async def after_llm(self, token, stats, n_calls):
        await self.base.after_llm(token, stats, n_calls)

    async def after_tool(self, name, args, result):
        await self.base.after_tool(name, args, result)

    async def guard_warning(self, reason):
        await self.base.guard_warning(reason)

    async def summarize(self, messages, client, window):
        return await self.base.summarize(messages, client, window)

    async def checkpoint(self, actions):
        return None
