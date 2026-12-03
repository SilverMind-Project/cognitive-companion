"""Persistence helpers for guided-task services."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, func, select, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.exceptions import ConflictError
from backend.models.guided_task import GuidedSession, GuidedSessionEvent, Routine, RoutineStep
from backend.services.guided_task.domain import LIVE_STATUSES


class GuidedTaskStore:
    """Small SQLAlchemy store with explicit session ownership."""

    def __init__(self, db_factory: Callable[[], Session]) -> None:
        self._db_factory = db_factory

    def get_routine(self, routine_id: int) -> Routine | None:
        db = self._db_factory()
        try:
            return db.get(Routine, routine_id)
        finally:
            db.close()

    def list_routines(
        self, *, person_id: str | None = None, limit: int = 20, offset: int = 0
    ) -> tuple[list[Routine], int]:
        db = self._db_factory()
        try:
            stmt = select(Routine).order_by(Routine.id.desc())
            if person_id is not None:
                stmt = stmt.where(Routine.person_id == person_id)
            total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
            rows = list(db.execute(stmt.limit(limit).offset(offset)).scalars().all())
            return rows, total
        finally:
            db.close()

    def create_routine(self, **values: Any) -> Routine:
        db = self._db_factory()
        try:
            routine = Routine(**values)
            db.add(routine)
            db.commit()
            db.refresh(routine)
            return routine
        finally:
            db.close()

    def update_routine(self, routine_id: int, **values: Any) -> Routine | None:
        db = self._db_factory()
        try:
            routine = db.get(Routine, routine_id)
            if routine is None:
                return None
            for key, value in values.items():
                setattr(routine, key, value)
            db.commit()
            db.refresh(routine)
            return routine
        finally:
            db.close()

    def delete_routine(self, routine_id: int) -> bool:
        """Delete a routine that has never run; return False when it does not exist.

        A routine with any session is refused: sessions are the caregiver's audit
        trail and the source of routine metrics, and they reference the routine
        with a required key, so deleting it would have to destroy that history.
        Disabling the routine is the supported way to retire it.
        """
        db = self._db_factory()
        try:
            routine = db.get(Routine, routine_id)
            if routine is None:
                return False
            has_history = db.execute(
                select(GuidedSession.id).where(GuidedSession.routine_id == routine_id).limit(1)
            ).first()
            if has_history is not None:
                raise ConflictError(
                    "This routine has session history, so it cannot be deleted. "
                    "Disable it instead to stop it from running."
                )
            db.delete(routine)
            db.commit()
            return True
        finally:
            db.close()

    def replace_steps(self, routine_id: int, steps_data: list[dict[str, Any]]) -> list[RoutineStep]:
        db = self._db_factory()
        try:
            db.query(RoutineStep).filter(RoutineStep.routine_id == routine_id).delete(
                synchronize_session=False
            )
            new_steps = [RoutineStep(routine_id=routine_id, **s) for s in steps_data]
            db.add_all(new_steps)
            db.commit()
            for step in new_steps:
                db.refresh(step)
            return new_steps
        finally:
            db.close()

    def count_steps(self, routine_id: int) -> int:
        db = self._db_factory()
        try:
            return int(
                db.execute(
                    select(func.count()).where(RoutineStep.routine_id == routine_id)
                ).scalar_one()
            )
        finally:
            db.close()

    def list_sessions(
        self,
        *,
        person_id: str | None = None,
        status: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[GuidedSession], int]:
        db = self._db_factory()
        try:
            stmt = select(GuidedSession).order_by(GuidedSession.started_at.desc())
            if person_id is not None:
                stmt = stmt.where(GuidedSession.person_id == person_id)
            if status is not None:
                stmt = stmt.where(GuidedSession.status == status)
            total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
            rows = list(db.execute(stmt.limit(limit).offset(offset)).scalars().all())
            return rows, total
        finally:
            db.close()

    def list_steps(self, routine_id: int) -> list[RoutineStep]:
        db = self._db_factory()
        try:
            stmt = (
                select(RoutineStep)
                .where(RoutineStep.routine_id == routine_id)
                .order_by(RoutineStep.ord)
            )
            return list(db.execute(stmt).scalars().all())
        finally:
            db.close()

    def create_session(
        self,
        *,
        routine_id: int,
        person_id: str,
        status: str,
        execution_id: int | None,
        surface_id: str | None,
        now: datetime,
    ) -> GuidedSession:
        """Create a session row.

        Raises ``ConflictError`` on a concurrent-start race the read-check in
        ``request_start`` missed: the partial unique index
        ``uq_guided_sessions_one_live_per_person`` (M25/G19) is the actual
        enforcement, and this is the single place its violation is mapped
        onto the same error the read-check already raises.
        """
        db = self._db_factory()
        try:
            session = GuidedSession(
                routine_id=routine_id,
                person_id=person_id,
                execution_id=execution_id,
                surface_id=surface_id,
                status=status,
                current_step_ord=0,
                attempts=0,
                started_at=now,
                last_activity_at=now,
            )
            db.add(session)
            try:
                db.commit()
            except IntegrityError as exc:
                db.rollback()
                raise ConflictError(
                    f"Live guided session already exists for person '{person_id}'"
                ) from exc
            db.refresh(session)
            return session
        finally:
            db.close()

    def get_session(self, session_id: int) -> GuidedSession | None:
        db = self._db_factory()
        try:
            return db.get(GuidedSession, session_id)
        finally:
            db.close()

    def get_live_session_for_person(self, person_id: str) -> GuidedSession | None:
        db = self._db_factory()
        try:
            stmt = (
                select(GuidedSession)
                .where(
                    GuidedSession.person_id == person_id,
                    GuidedSession.status.in_(LIVE_STATUSES),
                )
                .order_by(GuidedSession.started_at.desc())
            )
            return db.execute(stmt).scalars().first()
        finally:
            db.close()

    def list_live_sessions(self) -> list[GuidedSession]:
        db = self._db_factory()
        try:
            stmt = select(GuidedSession).where(GuidedSession.status.in_(LIVE_STATUSES))
            return list(db.execute(stmt).scalars().all())
        finally:
            db.close()

    def list_summoning_sessions(self) -> list[GuidedSession]:
        db = self._db_factory()
        try:
            stmt = select(GuidedSession).where(GuidedSession.status == "summoning")
            return list(db.execute(stmt).scalars().all())
        finally:
            db.close()

    def update_session(self, session_id: int, **values: Any) -> GuidedSession | None:
        db = self._db_factory()
        try:
            session = db.get(GuidedSession, session_id)
            if session is None:
                return None
            for key, value in values.items():
                setattr(session, key, value)
            db.commit()
            db.refresh(session)
            return session
        finally:
            db.close()

    def add_event(
        self,
        *,
        session_id: int,
        at: datetime,
        kind: str,
        step_ord: int | None,
        actor: str | None,
        detail: dict | None = None,
    ) -> GuidedSessionEvent:
        db = self._db_factory()
        try:
            event = GuidedSessionEvent(
                session_id=session_id,
                at=at,
                kind=kind,
                step_ord=step_ord,
                actor=actor,
                detail=detail,
            )
            db.add(event)
            db.commit()
            db.refresh(event)
            return event
        finally:
            db.close()

    def latest_event_at(
        self,
        *,
        session_id: int,
        kind: str,
        step_ord: int | None,
        any_step: bool = False,
        detail_condition: str | None = None,
    ) -> datetime | None:
        """When the latest event of ``kind`` happened.

        ``step_ord=None`` matches session-level events (no step); ``any_step``
        ignores the step entirely. ``detail_condition`` narrows to events whose
        ``detail.condition`` matches.
        """
        db = self._db_factory()
        try:
            step_filter: ColumnElement[bool]
            if any_step:
                step_filter = true()
            elif step_ord is None:
                step_filter = GuidedSessionEvent.step_ord.is_(None)
            else:
                step_filter = GuidedSessionEvent.step_ord == step_ord
            stmt = (
                select(GuidedSessionEvent.at)
                .where(
                    GuidedSessionEvent.session_id == session_id,
                    GuidedSessionEvent.kind == kind,
                    step_filter,
                )
                .order_by(GuidedSessionEvent.at.desc())
            )
            if detail_condition is not None:
                stmt = stmt.where(GuidedSessionEvent.detail["condition"].astext == detail_condition)
            return db.execute(stmt).scalars().first()
        finally:
            db.close()

    def summon_timeout_for(self, session_id: int) -> int | None:
        """The session's original summon budget, from its ``summon_started`` event.

        Returns ``None`` when the event is missing (e.g. a session started
        without presence gating); callers fall back to a global default and
        log the fallback (G9).
        """
        db = self._db_factory()
        try:
            stmt = (
                select(GuidedSessionEvent.detail)
                .where(
                    GuidedSessionEvent.session_id == session_id,
                    GuidedSessionEvent.kind == "summon_started",
                )
                .order_by(GuidedSessionEvent.at.desc())
                .limit(1)
            )
            detail = db.execute(stmt).scalars().first()
            if not detail:
                return None
            value = detail.get("summon_timeout_s")
            return int(value) if value is not None else None
        finally:
            db.close()

    def count_events(
        self,
        *,
        session_id: int,
        kind: str,
        step_ord: int | None = None,
        since: datetime | None = None,
    ) -> int:
        """Count a session's events of ``kind``, optionally on one step and at or after ``since``."""
        db = self._db_factory()
        try:
            stmt = select(func.count(GuidedSessionEvent.id)).where(
                GuidedSessionEvent.session_id == session_id,
                GuidedSessionEvent.kind == kind,
            )
            if step_ord is not None:
                stmt = stmt.where(GuidedSessionEvent.step_ord == step_ord)
            if since is not None:
                stmt = stmt.where(GuidedSessionEvent.at >= since)
            return int(db.execute(stmt).scalar_one())
        finally:
            db.close()

    def has_event(
        self,
        *,
        session_id: int,
        kind: str,
        step_ord: int | None,
        detail_condition: str,
        since: datetime | None = None,
    ) -> bool:
        """Whether an event of ``kind`` with ``detail.condition`` exists on the step.

        ``since`` limits the check to events at or after that instant, which is
        how a condition is re-armed after a caregiver releases takeover.
        """
        db = self._db_factory()
        try:
            step_filter = (
                GuidedSessionEvent.step_ord.is_(None)
                if step_ord is None
                else GuidedSessionEvent.step_ord == step_ord
            )
            stmt = (
                select(GuidedSessionEvent.id)
                .where(
                    GuidedSessionEvent.session_id == session_id,
                    GuidedSessionEvent.kind == kind,
                    step_filter,
                    GuidedSessionEvent.detail["condition"].astext == detail_condition,
                )
                .limit(1)
            )
            if since is not None:
                stmt = stmt.where(GuidedSessionEvent.at >= since)
            return db.execute(stmt).scalars().first() is not None
        finally:
            db.close()

    def list_events(self, *, session_id: int, limit: int = 20) -> list[GuidedSessionEvent]:
        db = self._db_factory()
        try:
            stmt = (
                select(GuidedSessionEvent)
                .where(GuidedSessionEvent.session_id == session_id)
                .order_by(GuidedSessionEvent.at.desc(), GuidedSessionEvent.id.desc())
                .limit(limit)
            )
            events = list(db.execute(stmt).scalars().all())
            events.reverse()
            return events
        finally:
            db.close()

    def prune_events_before(self, cutoff: datetime) -> int:
        """Delete events belonging to completed sessions older than ``cutoff``.

        Scoping to completed sessions whose ``completed_at < cutoff`` keeps
        retained and live sessions' event timelines intact.
        """
        db = self._db_factory()
        try:
            prunable_sessions = select(GuidedSession.id).where(
                GuidedSession.completed_at.isnot(None),
                GuidedSession.completed_at < cutoff,
            )
            rows = (
                db.query(GuidedSessionEvent)
                .filter(GuidedSessionEvent.session_id.in_(prunable_sessions))
                .delete(synchronize_session=False)
            )
            db.commit()
            return rows
        finally:
            db.close()

    def list_prunable_conversation_session_ids(self, cutoff: datetime) -> list[int]:
        """Conversation ids linked only to completed sessions older than ``cutoff``.

        Excludes any conversation still referenced by a live session or by any
        more recent completed session, so retention pruning never deletes a
        conversation a resident, caregiver, or recent session still relies on.
        """
        db = self._db_factory()
        try:
            retained_conversation_ids = select(GuidedSession.conversation_session_id).where(
                GuidedSession.conversation_session_id.isnot(None),
                (GuidedSession.status.in_(LIVE_STATUSES)) | (GuidedSession.completed_at >= cutoff),
            )
            stmt = (
                select(GuidedSession.conversation_session_id)
                .where(
                    GuidedSession.completed_at.isnot(None),
                    GuidedSession.completed_at < cutoff,
                    GuidedSession.conversation_session_id.isnot(None),
                    GuidedSession.conversation_session_id.not_in(retained_conversation_ids),
                )
                .distinct()
            )
            return [int(row) for row in db.execute(stmt).scalars().all() if row is not None]
        finally:
            db.close()

    def prune_sessions_before(self, cutoff: datetime) -> int:
        db = self._db_factory()
        try:
            rows = (
                db.query(GuidedSession)
                .filter(
                    GuidedSession.completed_at.isnot(None),
                    GuidedSession.completed_at < cutoff,
                )
                .delete(synchronize_session=False)
            )
            db.commit()
            return rows
        finally:
            db.close()
