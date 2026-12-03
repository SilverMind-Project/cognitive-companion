"""Bounded vision/response disagreement resolution (G1/D24), split out of
``runtime.py`` to keep that module under the package's 500-line guard.

Leaf module: takes explicit parameters (the runtime context, session,
routine, steps) rather than depending on ``runtime.py``, so ``runtime.py``
can import this without creating a cycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from backend.models.guided_task import GuidedSession as GuidedSessionModel
from backend.models.guided_task import Routine, RoutineStep
from backend.services.guided_task.context import RuntimeContext
from backend.services.guided_task.domain import (
    CompletionGateConfig,
    Decision,
    VisionGateConfig,
)
from backend.services.guided_task.policy import resolve_policy, resolve_vision_override
from backend.services.guided_task.state_machine import GuidedTaskStateMachine


@dataclass
class DisagreementOutcome:
    """What ``handle_completion`` should do after a resident/vision disagreement."""

    decision: Decision
    apply: bool
    advance: bool
    event_kind: str = ""
    detail: dict | None = None


async def resolve_vision_disagreement(
    *,
    ctx: RuntimeContext,
    session: GuidedSessionModel,
    routine: Routine,
    step: RoutineStep,
    steps: list[RoutineStep],
    vision_detail: dict[str, Any],
    evidence: dict[str, Any],
    result_reason: str,
    now: datetime,
) -> DisagreementOutcome:
    """Resolve the bounded-disagreement escape hatch (D24) for one "not done" tick.

    Called only when the resident asserted "done" (``evidence["confirmed"]``)
    while the vision gate disagreed. Counts recorded ``vision_confirm``
    disagreement events for this step and either holds (``apply=False``,
    caller returns ``decision_descriptor`` without persisting anything new),
    escalates, or defers to her word and advances -- mirroring the
    pre-extraction inline logic in ``handle_completion`` exactly.
    """
    gate_cfg = CompletionGateConfig.model_validate(step.completion_gate or {})
    vision_cfg = gate_cfg.vision or VisionGateConfig()
    confirm_cfg = vision_cfg.confirm

    max_disagreements = resolve_vision_override(
        confirm_cfg.max_disagreements if confirm_cfg else None,
        settings=ctx.settings,
        settings_path="guided_task.vision.confirm.max_disagreements",
        cast=int,
        default=2,
    )
    on_max = resolve_vision_override(
        confirm_cfg.on_max_disagreements if confirm_cfg else None,
        settings=ctx.settings,
        settings_path="guided_task.vision.confirm.on_max_disagreements",
        cast=str,
        default="advance",
    )

    # Count disagreements in the DB for this step_ord.
    # Since the current one was just recorded, we fetch all of them.
    from sqlalchemy import select

    from backend.models.guided_task import GuidedSessionEvent

    db = ctx.db_factory()
    try:
        stmt = select(GuidedSessionEvent).where(
            GuidedSessionEvent.session_id == session.id,
            GuidedSessionEvent.step_ord == step.ord,
            GuidedSessionEvent.kind == "vision_confirm",
        )
        events = db.execute(stmt).scalars().all()
        total_disagreements = sum(
            1 for e in events if e.detail and e.detail.get("complete") is False
        )
    finally:
        db.close()

    if total_disagreements < max_disagreements:
        decision = Decision.hold(session, "wait", vision_detail.get("reason") or result_reason)
        return DisagreementOutcome(decision=decision, apply=False, advance=False)

    # Bounded disagreement threshold reached: defer to her word or escalate
    if on_max == "escalate":
        decision = Decision(
            kind="escalate",
            next_status="escalated",
            next_step_ord=session.current_step_ord,
            attempts=session.attempts,
            reason="vision_disagreement_escalation",
            emergency=False,
        )
        return DisagreementOutcome(
            decision=decision,
            apply=True,
            advance=False,
            event_kind="vision_deferred",
            detail={
                "completion_reason": "vision_deferred_to_response",
                "disagreements": total_disagreements,
                "last_vision_reason": vision_detail.get("reason"),
                "action": "escalate",
            },
        )

    decision = GuidedTaskStateMachine.decide(
        ctx.session_view(session, steps),
        ctx.step_view(step),
        "step_completed",
        resolve_policy(routine, step, ctx.settings),
        now,
        evidence=evidence,
    )
    return DisagreementOutcome(
        decision=decision,
        apply=True,
        advance=True,
        event_kind="vision_deferred",
        detail={
            "completion_reason": "vision_deferred_to_response",
            "disagreements": total_disagreements,
            "last_vision_reason": vision_detail.get("reason"),
            "action": "advance",
        },
    )


async def resolve_completion_hold(
    *,
    ctx: RuntimeContext,
    session: GuidedSessionModel,
    routine: Routine,
    step: RoutineStep,
    steps: list[RoutineStep],
    mode: str,
    evaluation_details: list[dict[str, Any]],
    evidence: dict[str, Any],
    result_reason: str,
    now: datetime,
) -> DisagreementOutcome:
    """Handle an incomplete gate evaluation: vision disagreement, ``mode="all"``
    assist hold (with ``gate_held`` audit event and bounded deferral), or plain wait."""
    vision_detail = next((d for d in evaluation_details if d["kind"] == "vision_confirm"), None)
    if (
        evidence.get("confirmed") is True
        and vision_detail is not None
        and vision_detail.get("complete") is False
    ):
        return await resolve_vision_disagreement(
            ctx=ctx,
            session=session,
            routine=routine,
            step=step,
            steps=steps,
            vision_detail=vision_detail,
            evidence=evidence,
            result_reason=result_reason,
            now=now,
        )

    if (
        evidence.get("confirmed") is True
        and mode == "all"
        and result_reason == "not_all_gates_complete"
    ):
        failed_assists = [
            str(d["kind"])
            for d in evaluation_details
            if d["kind"] not in ("response", "vision_confirm") and not d.get("complete")
        ]
        ctx.store.add_event(
            session_id=session.id,
            at=now,
            kind="gate_held",
            step_ord=step.ord,
            actor="system",
            detail={
                "reason": result_reason,
                "failed_assists": failed_assists,
                "gates": evaluation_details,
            },
        )
        gate_cfg = CompletionGateConfig.model_validate(step.completion_gate or {})
        confirm_cfg = (gate_cfg.vision or VisionGateConfig()).confirm
        max_disagreements = resolve_vision_override(
            confirm_cfg.max_disagreements if confirm_cfg else None,
            settings=ctx.settings,
            settings_path="guided_task.vision.confirm.max_disagreements",
            cast=int,
            default=2,
        )
        on_max = resolve_vision_override(
            confirm_cfg.on_max_disagreements if confirm_cfg else None,
            settings=ctx.settings,
            settings_path="guided_task.vision.confirm.on_max_disagreements",
            cast=str,
            default="advance",
        )
        total_holds = ctx.store.count_events(
            session_id=session.id, kind="gate_held", step_ord=step.ord
        )
        if total_holds < max_disagreements:
            return DisagreementOutcome(
                decision=Decision.hold(session, "wait", result_reason),
                apply=False,
                advance=False,
            )
        if on_max == "escalate":
            return DisagreementOutcome(
                decision=Decision(
                    kind="escalate",
                    next_status="escalated",
                    next_step_ord=session.current_step_ord,
                    attempts=session.attempts,
                    reason="assist_disagreement_escalation",
                    emergency=False,
                ),
                apply=True,
                advance=False,
                event_kind="assist_deferred",
                detail={
                    "completion_reason": "assist_deferred_to_response",
                    "disagreements": total_holds,
                    "failed_assists": failed_assists,
                    "action": "escalate",
                },
            )
        decision = GuidedTaskStateMachine.decide(
            ctx.session_view(session, steps),
            ctx.step_view(step),
            "step_completed",
            resolve_policy(routine, step, ctx.settings),
            now,
            evidence=evidence,
        )
        return DisagreementOutcome(
            decision=decision,
            apply=True,
            advance=True,
            event_kind="assist_deferred",
            detail={
                "completion_reason": "assist_deferred_to_response",
                "disagreements": total_holds,
                "failed_assists": failed_assists,
                "action": "advance",
            },
        )

    return DisagreementOutcome(
        decision=Decision.hold(session, "wait", result_reason),
        apply=False,
        advance=False,
    )
