"""Physical confirmation policy for sensitive desktop actions.

The low-level keyboard hook in ``platform.input_controller`` only arms and consumes a
request. The decision to wait, what to show, how to audit the outcome and which refusal
envelope to return belongs to this safety module, where it cannot be bypassed by changing
an input driver or a single action handler.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from autopilot import config
from autopilot.config import AutopilotState
from autopilot.safety import audit, risk

logger = logging.getLogger(__name__)


class ConfirmationController(Protocol):
    """The part of the input controller the policy needs."""

    state: AutopilotState

    def request_physical_confirmation(self, description: str) -> Any: ...

    def cancel_physical_confirmation(self, request: Any) -> None: ...


class ConfirmationOverlay(Protocol):
    """The part of the HUD the policy needs."""

    @property
    def sig_confirmation_request(self) -> Any: ...

    @property
    def sig_confirmation_clear(self) -> Any: ...


class ConfirmationAudit(Protocol):
    """The part of the audit trail the policy needs."""

    def record(self, record: audit.TraceRecord) -> None: ...


async def require_physical_confirmation(
    *,
    input_ctrl: ConfirmationController | None,
    overlay: ConfirmationOverlay | None,
    trail: ConfirmationAudit,
    level: risk.Risk,
    description: str,
    paused_message: str,
) -> dict[str, Any] | None:
    """Hold a sensitive action until the operator presses the configured hotkey.

    Approval is never inferred from the conversation, a tool parameter or an injected
    keystroke. It comes from the request armed in the low-level hook, is bound to this
    one call and is cancelled in ``finally`` so a timeout cannot leave an armed approval
    for the next action. A timeout returns ``refused`` rather than ``error``: the action
    did not fail, it simply did not receive separate approval.
    """
    if not config.SENSITIVE_CONFIRMATION_ENABLED:
        return None
    if not (level.critical_app or level.confirmation_required):
        return None

    timeout_s = max(0.1, float(config.SENSITIVE_CONFIRMATION_TIMEOUT_S))
    hotkey = config.SENSITIVE_CONFIRMATION_HOTKEY
    shown = f"{description}; {hotkey}, {timeout_s:g} с"
    try:
        request = input_ctrl.request_physical_confirmation(shown)
    except Exception as exc:
        logger.error("Cannot arm physical confirmation: %s", exc)
        return {
            "status": "refused",
            "guard": "physical_confirmation",
            "sensitive_app": level.app,
            "message": (
                "Не удалось включить физическое подтверждение; чувствительное "
                f"действие не выполнено. Причина: {exc}"
            ),
        }

    try:
        try:
            overlay.sig_confirmation_request.emit(shown, int(timeout_s + 0.999))
        except Exception as exc:  # presentation must not approve or refuse by itself
            logger.debug("confirmation prompt failed: %s", exc)
        trail.record(audit.TraceRecord(
            action="physical_confirmation", kind="request", target=description,
            level=level.level, status="pending",
            message=f"ожидается {hotkey} в течение {timeout_s:g} с"))

        approved = await asyncio.to_thread(request.event.wait, timeout_s)
        state = getattr(input_ctrl, "state", None)
        if approved and state == AutopilotState.USER_OVERRIDE:
            outcome = "interrupted"
        else:
            outcome = "confirmed" if approved else "timeout"
    finally:
        input_ctrl.cancel_physical_confirmation(request)
        try:
            overlay.sig_confirmation_clear.emit()
        except Exception as exc:  # pragma: no cover - presentation must not fail actions
            logger.debug("confirmation clear failed: %s", exc)

    trail.record(audit.TraceRecord(
        action="physical_confirmation", kind=outcome, target=description,
        level=level.level, ok=(outcome == "confirmed"), status=outcome))
    if outcome == "confirmed":
        return None
    if outcome == "interrupted":
        return {
            "status": "interrupted",
            "state": AutopilotState.USER_OVERRIDE.value,
            "message": paused_message,
        }
    return {
        "status": "refused",
        "guard": "physical_confirmation",
        "sensitive_app": level.app,
        "message": (
            f"Физическое подтверждение не получено за {timeout_s:g} с. "
            f"Чувствительное действие не выполнено: нажмите {hotkey}, "
            "когда демон покажет запрос на HUD, и повторите вызов."
        ),
    }
