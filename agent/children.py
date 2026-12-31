"""Сторонні сервери, які підняв цей запуск Ігоря (Ollama, Strata): бекенд повідомляє, лаунчер при закритті зупиняє.

Сигнал іде через ФАЙЛ (шлях дає лаунчер у env LCA_CHILDREN_FILE), а не лише через stdout: у зібраному .exe без консолі
stdout робочого процесу Granian нікуди не веде, print губився — і модель лишалась у пам'яті після закриття Ігоря.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

ENV = "LCA_CHILDREN_FILE"


def new_file() -> Path:
    """Порожній файл сигналів для цього запуску лаунчера."""
    fd, name = tempfile.mkstemp(prefix="igor-children-", suffix=".txt")
    os.close(fd)
    return Path(name)


def announce(line: str) -> None:
    """Повідомити лаунчер (рядок на кшталт STRATA_STARTED:<тека>). Ніколи не падає."""
    try:
        print(line, flush=True)
    except Exception:                                    # noqa: BLE001 — консолі може не бути
        pass
    path = os.environ.get(ENV)
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def read(path: str | Path | None) -> list[str]:
    try:
        return Path(path).read_text(encoding="utf-8").splitlines() if path else []
    except OSError:
        return []
