"""The text the model is given when an active pause refuses an action."""
from __future__ import annotations

from autopilot import config


def pause_message() -> str:
    """Text handed to the model when an action is refused by an active pause.

    Reads the threshold at call time rather than at import, so the message and the
    policy cannot disagree: a monkeypatched or reconfigured IDLE_RESUME_SECONDS is
    reflected in what the agent is told, and a disabled auto-release says so
    instead of promising a resume that will never come.
    """
    head = "PAUSE: Пользователь перехватил управление мышью/клавиатурой. Действие не исполнено. "
    tail = (
        " Наблюдательные инструменты доступны и во время паузы. Для немедленного "
        "возврата управления вызовите take_control или reset_user_override."
    )
    if config.IDLE_RESUME_SECONDS > 0:
        return (
            head
            + f"Пауза снимется сама, как только пользователь не будет трогать ввод "
              f"{config.IDLE_RESUME_SECONDS:g} с подряд: повторите вызов, если задача "
                "всё ещё актуальна."
            + " Любое новое физическое движение мыши или нажатие клавиши снова "
              "приостановит агента."
            + tail
        )
    return (
        head
        + "Авто-снятие отключено (IDLE_RESUME_SECONDS=0): управление возвращается "
          "только через take_control, reset_user_override или Ctrl+Alt+Space "
          "со стороны пользователя."
        + tail
    )
