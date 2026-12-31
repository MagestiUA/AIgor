"""Сигнал «цей запуск Ігоря підняв Strata/Ollama» доходить до лаунчера файлом, навіть коли stdout воркера немає
(зібраний .exe без консолі), і при закритті обидва сервери зупиняються."""
import logging
import os
import sys
from unittest import mock

import main as launcher
from agent import children, strata


def run() -> None:
    f = children.new_file()
    try:
        with mock.patch.dict(os.environ, {children.ENV: str(f)}), mock.patch.object(sys, "stdout", None):
            children.announce("OLLAMA_SERVER_PID:4321")
            children.announce(r"STRATA_STARTED:F:\Моя Strata")
        state = {"ollama_pid": None, "strata_dir": None, "file": f}
        with mock.patch.object(launcher, "_kill_tree") as kill, \
                mock.patch.object(strata, "stop", return_value=(True, "Stopped")) as stop:
            launcher._stop_children(state, logging.getLogger("t"))
            kill.assert_called_once_with(4321)
            stop.assert_called_once_with(r"F:\Моя Strata")
        assert not f.exists()
        # нічого не піднімали -> нічого не зупиняємо (чужу Strata/Ollama не чіпаємо)
        f2 = children.new_file()
        with mock.patch.object(launcher, "_kill_tree") as kill, mock.patch.object(strata, "stop") as stop:
            launcher._stop_children({"ollama_pid": None, "strata_dir": None, "file": f2}, logging.getLogger("t"))
            assert not kill.called and not stop.called
    finally:
        f.unlink(missing_ok=True)
    # без лаунчера (env немає) announce просто друкує й не падає
    with mock.patch.dict(os.environ), mock.patch("builtins.print"):
        os.environ.pop(children.ENV, None)
        children.announce("STRATA_STARTED:x")
    print("OK: children — сигнал через файл без stdout, зупинка своїх серверів, чужі не чіпаємо")


if __name__ == "__main__":
    run()
