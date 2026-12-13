"""Бюджети контексту/вкладень, що залежать від бекенда.

Проєкт народжувався під слабку локальну модель з малим контекстом (gemma4/Qwen3-Coder
через Ollama): усе тримається в файлах, дайджестах і підсумках розміром ~32k символів.
Сервер на H100 (Qwen3.8-27B, 256k токенів) дозволяє на порядок більше — головне, щоб
сумарно вміщалось у 256k (кеш спільний лише на 1–2 одночасних користувачів, тож
сильно економити не треба).

Символи, не токени: кирилиця+код ≈ 2.5–3.2 симв./токен.
get() читає ефективний бекенд із налаштувань щоразу (його можна змінити в UI без
перезапуску). FORCE — для тестів: зафіксувати набір незалежно від налаштувань.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Limits:
    chunk: int          # символів за один read_attachment (пагінація)
    inline: int         # сумарний розмір вкладень, що вшиваємо в повідомлення без тулів
    summary: int        # бюджет підсумку розмови (convo.compact_tail); частка — межа дослівного хвоста
    digest: int         # бюджет дайджесту великого файлу
    topic: int          # бюджет нотатки теми (chat)
    history_msgs: int   # скільки останніх повідомлень чату йде в контекст
    max_file: int       # макс. розмір одного вкладення, байт
    file_chars: int     # скільки символів файлу зберігаємо при завантаженні
    read_chars: int     # скільки символів віддає один read_file (далі — offset)
    context_tokens: int  # розмір вікна моделі (для панелі «Контекст»)
    hard_iters: int      # запобіжник довжини кроку (за прогресом стежить LoopGuard; 0 → 30)
    map_chars: int       # бюджет «Карти проєкту» в контексті (символи)
    # Милиці під слабку модель (docs/uk/CRUTCHES.md A1/A2/A4/A5): виконання «просочених» викликів
    # тулів з тексту, nudge за regex-евристиками, самовільне читання вкладень за
    # «оголошеним наміром», повтор при self-talk. На сильній моделі вони шкодять:
    # живий тест T5 — 11/12 звичайних текстових відповідей з прикладом JSON було б
    # ВИКОНАНО як виклик write_file.
    weak_model_fixes: bool


# Набір для СЛАБКОЇ моделі (малі бюджети + милиці weak_model_fixes) — застосунок його не використовує (get() завжди
# повертає серверні правила під вікно моделі); лишився для тестів режиму слабкої моделі. Продакшн-набір — production().
LOCAL = Limits(chunk=32_000, inline=32_000, summary=32_000, digest=96_000, topic=96_000,
               history_msgs=20, max_file=200 * 1024, file_chars=12_000, read_chars=8_000, context_tokens=131_072, hard_iters=0, map_chars=3500,
               weak_model_fixes=True)

# ~256k токенів: найбільший одночасний внесок (вкладення inline ≈ 80k ток. + підсумок
# ≈ 40k при 2.5 симв./ток.) ≈ 120k, тобто < 50% вікна — решта під історію, системні
# промпти, тули й відповідь.
REMOTE = Limits(chunk=120_000, inline=200_000, summary=100_000, digest=200_000,
                topic=200_000, history_msgs=40, max_file=2 * 1024 * 1024,
                file_chars=2 * 1024 * 1024, read_chars=150_000, context_tokens=262_144, hard_iters=60, map_chars=14000, weak_model_fixes=False)

FORCE: Limits | None = None


def scaled(base: Limits, window: int) -> Limits:
    """Ті ж правила, що й base, але бюджети (символи/токени) пропорційно зменшені під менше вікно моделі —
    для локальної моделі на «серверному» профілі (напр. 32k замість 262k). Лічильники (історія, ітерації) лишаються."""
    from dataclasses import replace
    k = max(0.02, min(1.0, window / base.context_tokens))
    sc = lambda v, lo=1000: max(lo, int(v * k))
    return replace(base, chunk=sc(base.chunk), inline=sc(base.inline), summary=sc(base.summary), digest=sc(base.digest),
                   topic=sc(base.topic), file_chars=sc(base.file_chars, 4000), read_chars=sc(base.read_chars, 4000),
                   map_chars=sc(base.map_chars, 1500), context_tokens=int(window))


def production(window: int | None = None) -> Limits:
    """Те, що get() дає за ТИПОВИХ налаштувань (локальна модель, вікно config.LOCAL_CTX, без милиць) — для тестів,
    щоб вони перевіряли той самий шлях, що працює в застосунку, а не набір слабкої моделі."""
    from . import config
    return scaled(REMOTE, window or config.LOCAL_CTX)


def get(settings: dict | None = None) -> Limits:
    """Ефективний набір бюджетів: FORCE (тести) > налаштування. Локально й на сервері — одні «серверні» правила;
    вікно можна перевизначити (llm_context), а «милиці» слабкої моделі вмикаються налаштуванням weak_model_fixes."""
    if FORCE is not None:
        return FORCE
    from . import backend
    from . import settings as S
    s = settings if settings is not None else S.load()
    try:
        win = int(str(s.get("llm_context") or "0").strip() or 0)      # свій розмір вікна з налаштувань
    except ValueError:
        win = 0
    b = backend.resolve(s)["backend"]
    if b != "openai":
        from . import config
        # локальний режим: ті самі «серверні» правила, але бюджети (ліміти перед стисненням тощо) під обране вікно;
        # типове вікно — своє для кожного рушія (Ollama на 16 ГБ — 64k, Strata з Qwen4 — 256k)
        lim = scaled(REMOTE, win if win >= 2048 else (config.STRATA_CTX if b == "strata" else config.LOCAL_CTX))
    else:
        lim = scaled(REMOTE, win) if 2048 <= win < REMOTE.context_tokens else REMOTE
    if s.get("weak_model_fixes") and not lim.weak_model_fixes:
        from dataclasses import replace
        lim = replace(lim, weak_model_fixes=True)
    return lim
