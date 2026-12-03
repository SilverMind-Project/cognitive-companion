"""Background tick: vision watch, resume-grace, and safety dispatch (M29).

Depends on ``runtime.py`` (``apply_decision``) and ``presentation.py``
(``broadcast_session_update``), both already-built collaborators injected
by the façade.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Any

from backend.core.config import SettingNotFoundError
from backend.core.logging import get_logger
from backend.core.template import render_template
from backend.models.guided_task import GuidedSession, Routine, RoutineStep
from backend.services.guided_task.context import RuntimeContext
from backend.services.guided_task.domain import CompletionGateConfig, VisionGateConfig
from backend.services.guided_task.policy import resolve_policy, resolve_vision_override
from backend.services.guided_task.presentation import Presentation
from backend.services.guided_task.runtime import Runtime
from backend.services.guided_task.state_machine import GuidedTaskStateMachine

logger = get_logger(__name__)

_SEVERITY_RANK = {"emergency": 4, "high": 3, "medium": 2, "low": 1}


class Watch:
    """Live session tick: vision watch, resume-grace abandon, safety events."""

    def __init__(
        self,
        ctx: RuntimeContext,
        runtime: Runtime,
        presentation: Presentation,
    ) -> None:
        self._ctx = ctx
        self._runtime = runtime
        self._presentation = presentation

    async def tick(self, now: datetime | None = None) -> None:
        ctx = self._ctx
        tick_at = now or ctx.now()
        for session in ctx.store.list_live_sessions():
            try:
                await self._tick_session(session, tick_at)
            except Exception:
                logger.exception("guided_watch_session_failed", session_id=session.id)

    def _stale(self, session: GuidedSession) -> GuidedSession | None:
        fresh = self._ctx.store.get_session(session.id)
        if (
            fresh is None
            or fresh.status != session.status
            or fresh.current_step_ord != session.current_step_ord
        ):
            return None
        return fresh

    async def _tick_session(self, session: GuidedSession, tick_at: datetime) -> None:
        ctx = self._ctx
        routine, steps = ctx.load_routine_steps(session.routine_id)
        step = ctx.step_by_ord(steps, session.current_step_ord)
        if session.status == "caregiver_takeover":
            return
        if session.status == "escalated":
            if (tick_at - session.last_activity_at).total_seconds() > self._escalation_grace_s():
                await self._abandon_escalated_unanswered(session, tick_at)
            return
        advanced = False
        if session.status in ("active", "waiting"):
            try:
                advanced = await self._evaluate_watch(session, routine, steps, step, tick_at)
            except Exception as e:
                logger.exception(
                    "watch_tick_failed", session_id=session.id, step_ord=step.ord, error=str(e)
                )
        if advanced:
            return
        policy = resolve_policy(routine, step, ctx.settings)
        if session.status == "summoning":
            summon_budget_s = max(
                policy.resume_grace_s, ctx.store.summon_timeout_for(session.id) or 0
            )
            if (tick_at - session.last_activity_at).total_seconds() > summon_budget_s:
                summon_policy = replace(policy, resume_grace_s=summon_budget_s)
                await self._abandon_idle_summon(
                    session, routine, steps, step, summon_policy, tick_at
                )
            return
        if session.status not in ("active", "waiting"):
            return
        ctx.ensure_timeout(session, routine, step, tick_at, finalize=self._runtime.on_step_timeout)
        observations = await ctx.safety_watch.evaluate(session=session)
        for cleared in (o for o in observations if o.get("cleared")):
            ctx.store.add_event(
                session_id=session.id,
                at=tick_at,
                kind="safety_condition_cleared",
                step_ord=step.ord,
                actor="system",
                detail={"condition": cleared["condition"]},
            )
        safety_events = [o for o in observations if not o.get("cleared")]
        if safety_events:
            await self._escalate_safety(
                session, routine, steps, step, policy, safety_events, tick_at
            )

    async def _abandon_idle_summon(
        self,
        session: GuidedSession,
        routine: Routine,
        steps: list[RoutineStep],
        step: RoutineStep,
        policy: Any,
        at: datetime,
    ) -> None:
        async with self._ctx.session_lock(session.id):
            fresh = self._stale(session)
            if fresh is None:
                return
            decision = GuidedTaskStateMachine.decide(
                self._ctx.session_view(fresh, steps),
                self._ctx.step_view(step),
                "resume",
                policy,
                at,
            )
            await self._runtime.apply_decision(
                session=fresh,
                routine=routine,
                steps=steps,
                decision=decision,
                now=at,
                event_kind="session_abandoned",
                actor="system",
                detail={"reason": decision.reason},
            )

    async def _escalate_safety(
        self,
        session: GuidedSession,
        routine: Routine,
        steps: list[RoutineStep],
        step: RoutineStep,
        policy: Any,
        safety_events: list[dict],
        at: datetime,
    ) -> None:
        """Escalate once per tick, on the most severe condition.

        Every condition is still recorded as its own ``safety_event`` row, for the
        audit trail and so each one is de-duplicated until the step is re-armed;
        the primary one is written by ``apply_decision`` itself.
        """
        async with self._ctx.session_lock(session.id):
            fresh = self._stale(session)
            if fresh is None:
                return
            primary = max(
                safety_events, key=lambda e: _SEVERITY_RANK.get(str(e.get("severity")), 0)
            )
            for secondary in safety_events:
                if secondary is primary:
                    continue
                self._ctx.store.add_event(
                    session_id=fresh.id,
                    at=at,
                    kind="safety_event",
                    step_ord=step.ord,
                    actor="system",
                    detail={**secondary, "coalesced_into": primary["condition"]},
                )
            decision = GuidedTaskStateMachine.decide(
                self._ctx.session_view(fresh, steps),
                self._ctx.step_view(step),
                "safety_event",
                policy,
                at,
                evidence=primary,
            )
            await self._runtime.apply_decision(
                session=fresh,
                routine=routine,
                steps=steps,
                decision=decision,
                now=at,
                event_kind="safety_event",
                actor="system",
                detail=primary,
            )
            await self._presentation.maybe_speak_hazard_reminder(fresh, routine, step, primary)

    async def _abandon_escalated_unanswered(
        self,
        session: GuidedSession,
        at: datetime,
    ) -> None:
        async with self._ctx.session_lock(session.id):
            fresh = self._stale(session)
            if fresh is None:
                return
            ctx = self._ctx
            updated = await self._runtime.abandon(fresh.id, now=at, outcome="escalated_unanswered")
            ctx.store.add_event(
                session_id=fresh.id,
                at=at,
                kind="session_abandoned",
                step_ord=fresh.current_step_ord,
                actor="system",
                detail={"outcome": "escalated_unanswered"},
            )
            await self._presentation.broadcast_session_update(
                updated,
                event_kind="session_abandoned",
                actor="system",
                detail={"outcome": "escalated_unanswered"},
                at=at,
            )

    def _escalation_grace_s(self) -> int:
        try:
            return self._ctx.settings.as_int("guided_task.escalation_grace_s")
        except SettingNotFoundError:
            return 1800

    async def _evaluate_watch(
        self,
        session: GuidedSession,
        routine: Routine,
        steps: list[RoutineStep],
        step: RoutineStep,
        now: datetime,
    ) -> bool:
        ctx = self._ctx
        gate_cfg = CompletionGateConfig.model_validate(step.completion_gate or {})
        vision_cfg = gate_cfg.vision or VisionGateConfig()
        watch_cfg = vision_cfg.watch
        confirm_cfg = vision_cfg.confirm

        def resolve_val(
            val: Any | None,
            default_path: str,
            type_cast: Callable[[Any], Any],
            fallback: Any = None,
        ) -> Any:
            return resolve_vision_override(
                val,
                settings=ctx.settings,
                settings_path=default_path,
                cast=type_cast,
                default=fallback,
            )

        enabled = resolve_val(
            watch_cfg.enabled if watch_cfg else None,
            "guided_task.vision.watch.enabled",
            bool,
            False,
        )
        if not enabled:
            return False

        tick_s = resolve_val(
            watch_cfg.tick_s if watch_cfg else None, "guided_task.vision.watch.tick_s", float, 20.0
        )

        # 1. Per-session watch throttle
        last_watch = ctx.last_watch_at.get((session.id, step.ord))
        if last_watch is not None:
            elapsed = (now - last_watch).total_seconds()
            if elapsed < tick_s:
                return False

        gate_graph_rule_id = vision_cfg.gate_graph_rule_id
        if not gate_graph_rule_id:
            return False

        # Update last watch timestamp
        ctx.last_watch_at[(session.id, step.ord)] = now

        # Resolve other profile keys
        window_s = resolve_val(
            watch_cfg.window_s if watch_cfg else None,
            "guided_task.vision.watch.window_s",
            float,
            4.0,
        )
        max_frames = resolve_val(
            watch_cfg.max_frames if watch_cfg else None,
            "guided_task.vision.watch.max_frames",
            int,
            3,
        )
        max_cameras = resolve_val(
            watch_cfg.max_cameras if watch_cfg else None,
            "guided_task.vision.max_cameras",
            int,
            3,
        )
        model_id = resolve_val(
            watch_cfg.model_id if watch_cfg else None, "guided_task.vision.watch.model_id", str
        )
        prune_heavy = resolve_val(None, "guided_task.vision.watch.prune_heavy", bool, True)

        # Watch has no dedicated min_confidence default; fall back to the confirm
        # threshold (step -> global -> 0.7) when watch leaves it unset.
        min_confidence = resolve_val(
            watch_cfg.min_confidence if watch_cfg else None,
            "guided_task.vision.watch.min_confidence",
            float,
        )
        if min_confidence is None:
            min_confidence = resolve_vision_override(
                confirm_cfg.min_confidence if confirm_cfg else None,
                settings=ctx.settings,
                settings_path="guided_task.vision.confirm.min_confidence",
                cast=float,
                default=0.7,
            )

        from backend.services.guided_task.gate_runner import GateProfile, GateRunContext

        watch_profile = GateProfile(
            name="watch",
            window_s=window_s,
            max_frames=max_frames,
            min_confidence=min_confidence,
            model_id=model_id,
            prune_heavy=prune_heavy,
        )

        # 2. Resolve cameras
        from backend.services.guided_task.camera_selection import select_cameras_tagged

        cameras = await select_cameras_tagged(
            person_id=session.person_id,
            step=step,
            zone_service=ctx.zone_service,
            person_location=ctx.person_location_service,
            bucketizer=ctx.bucketizer,
            event_aggregator=ctx.event_aggregator,
            camera_topology=ctx.camera_topology,
            identity_resolver=ctx.identity_ids_for_person,
            camera_source_resolver=ctx.camera_source_resolver,
            max_cameras=max_cameras,
        )
        if not cameras:
            return False

        # 3. Run GateGraphRunner
        if ctx.gate_runner is None:
            logger.warning("guided_watch_gate_runner_unavailable", session_id=session.id)
            return False

        room_name = None
        if ctx.person_location_service is not None:
            import contextlib

            with contextlib.suppress(Exception):
                location = await ctx.person_location_service.where_is(session.person_id)
                room_name = getattr(location, "room_name", None) if location is not None else None

        context = GateRunContext(
            person_id=session.person_id,
            room_name=room_name,
            sensor_id=None,
            session_id=str(session.id),
            step_ord=int(step.ord),
        )

        verdict = await ctx.gate_runner.run(
            gate_rule_id=gate_graph_rule_id,
            profile=watch_profile,
            cameras=cameras,
            context=context,
        )

        # Warm the watch cool-off slot unconditionally (the watch throttle needs
        # it); warm the confirm slot only on a positive verdict. A negative
        # watch verdict answering her actual "done" is the exact inversion of
        # D28's cache rationale (avoid dropping a valid "done"), so it must
        # never be reused as a confirm answer (G3).
        cache_key_watch = (str(session.id), int(step.ord), "watch")
        cache_key_confirm = (str(session.id), int(step.ord), "confirm")
        ctx.gate_runner.cache.put(cache_key_watch, verdict, now=now)
        if verdict.complete and verdict.confidence >= min_confidence:
            ctx.gate_runner.cache.put(cache_key_confirm, verdict, now=now)

        # Emit GuidedSessionEvent(kind="watch")
        formatted_cameras = [{"id": c.id, "source": c.source} for c in cameras]
        formatted_node_results = list(verdict.node_results.values())
        detail = {
            "profile": "watch",
            "gate_graph_rule_id": gate_graph_rule_id,
            "cameras": formatted_cameras,
            "complete": verdict.complete,
            "confidence": verdict.confidence,
            "reason": verdict.reason,
            "node_results": formatted_node_results,
            "cost": verdict.cost,
        }

        ctx.store.add_event(
            session_id=session.id,
            at=now,
            kind="watch",
            step_ord=step.ord,
            actor="system",
            detail=detail,
        )

        # Part B: Nag-suppression
        if verdict.complete and verdict.confidence >= min_confidence:
            ctx.progress_seen_at[(session.id, step.ord)] = now

        # Part C: Opt-in conservative auto-advance
        auto_advance = resolve_val(
            watch_cfg.auto_advance if watch_cfg else None,
            "guided_task.vision.watch.auto_advance",
            bool,
            False,
        )
        if auto_advance and not step.is_safety_critical:
            auto_advance_k = resolve_val(
                watch_cfg.auto_advance_k if watch_cfg else None,
                "guided_task.vision.watch.auto_advance_k",
                int,
                3,
            )
            db = ctx.db_factory()
            try:
                from sqlalchemy import select

                from backend.models.guided_task import GuidedSessionEvent

                stmt = (
                    select(GuidedSessionEvent)
                    .where(
                        GuidedSessionEvent.session_id == session.id,
                        GuidedSessionEvent.step_ord == step.ord,
                        GuidedSessionEvent.kind == "watch",
                    )
                    .order_by(GuidedSessionEvent.at.desc(), GuidedSessionEvent.id.desc())
                    .limit(auto_advance_k)
                )
                watch_events = list(db.execute(stmt).scalars().all())
            finally:
                db.close()

            if len(watch_events) >= auto_advance_k:
                all_complete = all(
                    bool((we.detail or {}).get("complete"))
                    and float((we.detail or {}).get("confidence", 0.0)) >= min_confidence
                    for we in watch_events
                )
                if all_complete:
                    async with ctx.session_lock(session.id):
                        fresh = self._stale(session)
                        if fresh is None:
                            return False
                        decision = GuidedTaskStateMachine.decide(
                            ctx.session_view(fresh, steps),
                            ctx.step_view(step),
                            "step_completed",
                            resolve_policy(routine, step, ctx.settings),
                            now,
                        )
                        speak_prefix = render_template(
                            ctx.voice_instructions.guided_task_auto_advance_prefix, {}
                        )
                        await self._runtime.apply_decision(
                            session=fresh,
                            routine=routine,
                            steps=steps,
                            decision=decision,
                            now=now,
                            event_kind="step_completed",
                            actor="orchestrator",
                            detail={
                                "completion_reason": "watch_auto_advance",
                                "streak": auto_advance_k,
                                "confidence": verdict.confidence,
                            },
                            speak_prefix=speak_prefix,
                        )
                    logger.info(
                        "guided_watch_auto_advanced",
                        session_id=session.id,
                        step_ord=step.ord,
                        streak=auto_advance_k,
                    )
                    return True
        return False
