from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.core.org_time import business_date
from app.models.attendance import Attendance
from app.models.employee import Employee
from app.models.project import Project
from app.models.task import Task
from app.models.task_assignment import TaskAssignment
from app.models.task_work_session import TaskWorkSession
from app.models.time_entry import TimeEntry
from app.schemas.work_session import (
    ActiveSessionResponse,
    DailySessionSummary,
    WorkSessionRead,
)
from app.services.audit_service import AuditService
from app.services.project_metrics_service import ProjectMetricsService


class WorkSessionService:
    SESSION_STATUSES = {
        "RUNNING",
        "PAUSED",
        "COMPLETED",
        "CANCELLED",
        "ABANDONED",
    }

    def __init__(self, db: Session, current_user_id: UUID | None = None):
        self.db = db
        self.current_user_id = current_user_id

    # ── Start a new work session ──────────────────────────────────────────────

    def start_session(
        self,
        task_id: UUID,
        project_id: UUID,
        session_type: str = "REGULAR",
    ) -> WorkSessionRead:
        if not self.current_user_id:
            raise ValueError("Current user is not set")

        employee_id = self.current_user_id

        # Validate employee
        employee = self.db.get(Employee, employee_id)
        if not employee:
            raise ValueError("Employee not found")

        # Validate task
        task = self.db.get(Task, task_id)
        if not task:
            raise ValueError("Task not found")
        if not task.is_active:
            raise ValueError("Cannot start a session on an inactive task")

        # Validate project
        project = self.db.get(Project, project_id)
        if not project:
            raise ValueError("Project not found")

        # Rule 10: Check no overlapping RUNNING/PAUSED sessions for same task+employee
        overlapping = self.db.scalar(
            select(func.count()).select_from(TaskWorkSession).where(
                TaskWorkSession.employee_id == employee_id,
                TaskWorkSession.task_id == task_id,
                TaskWorkSession.status.in_(["RUNNING", "PAUSED"]),
            )
        )
        if overlapping and overlapping > 0:
            raise ValueError(
                "You already have an active or paused session for this task"
            )

        # Rule 1: Check for any other RUNNING session (different task)
        # Use with_for_update() to prevent race condition
        running_sessions = self.db.scalars(
            select(TaskWorkSession).where(
                TaskWorkSession.employee_id == employee_id,
                TaskWorkSession.status == "RUNNING",
            ).with_for_update()
        ).all()
        if running_sessions:
            # Rule 2: Auto-pause ALL existing running sessions (defensive: normally just one)
            now = datetime.now(timezone.utc)
            for existing_active in running_sessions:
                existing_active.end_time = now
                existing_active.status = "PAUSED"
                diff = (now - existing_active.start_time).total_seconds() / 60.0
                existing_active.duration_minutes += int(diff)
                existing_active.pause_reason = (
                    f"Auto-paused: new session started for task {task_id}"
                )
            self.db.flush()

            for existing_active in running_sessions:
                AuditService.log(
                    self.db,
                    "task_work_session",
                    existing_active.id,
                    "AUTO_PAUSE",
                    performed_by=self.current_user_id,
                    new_value={
                        "paused_for_task": str(task_id),
                        "duration_minutes": existing_active.duration_minutes,
                    },
                )

        # Rule 6: Check attendance — must be clocked in today (org business date)
        today = business_date()
        attendance = self.db.scalar(
            select(Attendance).where(
                Attendance.employee_id == employee_id,
                Attendance.date == today,
                Attendance.clock_in.isnot(None),
                Attendance.clock_out.is_(None),
            )
        )
        if not attendance:
            raise ValueError(
                "You must be clocked in before starting a task session. "
                "Please clock in via attendance."
            )

        # Check task assignment
        assignment = self.db.scalar(
            select(TaskAssignment).where(
                TaskAssignment.task_id == task_id,
                TaskAssignment.employee_id == employee_id,
                TaskAssignment.status != "CANCELLED",
            )
        )
        if not assignment:
            raise ValueError(
                "You are not assigned to this task. "
                "Please request assignment from your manager."
            )

        # Create the session
        now = datetime.now(timezone.utc)
        session = TaskWorkSession(
            employee_id=employee_id,
            task_id=task_id,
            project_id=project_id,
            session_type=session_type,
            start_time=now,
            status="RUNNING",
            started_by=self.current_user_id,
        )
        self.db.add(session)

        # Auto-update task status to IN_PROGRESS if not started
        if task.status in ("NOT_STARTED", "YET_TO_START", "YET TO START"):
            task.status = "IN_PROGRESS"
            if not task.actual_start_date:
                task.actual_start_date = today
            self.db.flush()

        try:
            # A partial unique index (unique RUNNING session) guards against
            # concurrent duplicate active sessions; surface it as a clean 4xx.
            try:
                self.db.flush()
            except IntegrityError:
                self.db.rollback()
                raise ValueError("You already have an active session")

            AuditService.log(
                self.db,
                "task_work_session",
                session.id,
                "START",
                performed_by=self.current_user_id,
                new_value={
                    "task_id": str(task_id),
                    "project_id": str(project_id),
                    "session_type": session_type,
                },
            )
            self.db.commit()
        except ValueError:
            raise
        except Exception:
            self.db.rollback()
            raise

        # Task status may have changed to IN_PROGRESS — recalculate project metrics
        self._trigger_project_recalc(project_id)

        return self._build_read(session)

    # ── Pause a session ───────────────────────────────────────────────────────

    def pause_session(
        self, session_id: UUID, reason: str | None = None
    ) -> WorkSessionRead:
        session = self._get_session_or_raise(session_id)

        if session.employee_id != self.current_user_id:
            raise ValueError("You can only pause your own sessions")

        if session.status != "RUNNING":
            raise ValueError(
                f"Cannot pause a session with status '{session.status}'. "
                "Only RUNNING sessions can be paused."
            )

        now = datetime.now(timezone.utc)
        session.end_time = now
        session.status = "PAUSED"
        diff = (now - session.start_time).total_seconds() / 60.0
        session.duration_minutes += int(diff)
        session.pause_reason = reason or session.pause_reason

        try:
            self.db.flush()
            AuditService.log(
                self.db,
                "task_work_session",
                session.id,
                "PAUSE",
                performed_by=self.current_user_id,
                new_value={
                    "duration_minutes": session.duration_minutes,
                    "reason": reason,
                },
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return self._build_read(session)

    # ── Resume a paused session ───────────────────────────────────────────────

    def resume_session(self, session_id: UUID) -> WorkSessionRead:
        session = self._get_session_or_raise(session_id)

        if session.employee_id != self.current_user_id:
            raise ValueError("You can only resume your own sessions")

        if session.status != "PAUSED":
            raise ValueError(
                f"Cannot resume a session with status '{session.status}'. "
                "Only PAUSED sessions can be resumed."
            )

        # Rule 1: Check no other RUNNING session exists
        existing_active = self.db.scalar(
            select(TaskWorkSession).where(
                TaskWorkSession.employee_id == self.current_user_id,
                TaskWorkSession.status == "RUNNING",
                TaskWorkSession.id != session_id,
            )
        )
        if existing_active:
            raise ValueError(
                "You already have a running session. "
                "Pause or complete it before resuming this one."
            )

        now = datetime.now(timezone.utc)
        # DO NOT overwrite session.start_time — it must remain the original start time
        session.end_time = None
        session.status = "RUNNING"
        session.pause_reason = None

        try:
            self.db.flush()
            AuditService.log(
                self.db,
                "task_work_session",
                session.id,
                "RESUME",
                performed_by=self.current_user_id,
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return self._build_read(session)

    # ── Complete a session ────────────────────────────────────────────────────

    def complete_session(
        self, session_id: UUID, remarks: str | None = None, mark_task_complete: bool = False
    ) -> WorkSessionRead:
        session = self._get_session_or_raise(session_id)

        if session.employee_id != self.current_user_id:
            raise ValueError("You can only complete your own sessions")

        if session.status not in ("RUNNING", "PAUSED"):
            raise ValueError(
                f"Cannot complete a session with status '{session.status}'. "
                "Only RUNNING or PAUSED sessions can be completed."
            )

        now = datetime.now(timezone.utc)
        if session.status == "RUNNING":
            elapsed_secs = self._elapsed_seconds(session.start_time, now)
            session.duration_minutes += int(elapsed_secs // 60)

        session.end_time = now
        session.status = "COMPLETED"
        session.ended_by = self.current_user_id
        if remarks:
            session.remarks = remarks

        task_date = business_date(now)

        try:
            # Generate/merge the time entry BEFORE recomputing task.actual_hours
            # so the completed session's hours are immediately reflected on the task.
            self._generate_time_entry_from_session(session)
            self._recompute_task_actual_hours(session.task_id)

            # Rule 5: If employee marks the task itself as complete, update Task status
            if mark_task_complete:
                task = self.db.get(Task, session.task_id)
                if task and task.status not in ("COMPLETED", "CANCELLED"):
                    task.status = "COMPLETED"
                    if not task.actual_end_date:
                        task.actual_end_date = task_date
                    if not task.actual_delivery_date:
                        task.actual_delivery_date = task_date
                    task.progress = 1.0  # Numeric(5,4): 1.0 = 100%
                    self.db.flush()

            self.db.flush()
            AuditService.log(
                self.db,
                "task_work_session",
                session.id,
                "COMPLETE",
                performed_by=self.current_user_id,
                new_value={
                    "duration_minutes": session.duration_minutes,
                    "task_id": str(session.task_id),
                    "task_marked_complete": mark_task_complete,
                },
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        # Recalculate project metrics after session completion (actual_hours, progress, status)
        self._trigger_project_recalc(session.project_id)

        return self._build_read(session)

    # ── Cancel a session ──────────────────────────────────────────────────────

    def cancel_session(self, session_id: UUID) -> WorkSessionRead:
        session = self._get_session_or_raise(session_id)

        if session.employee_id != self.current_user_id:
            raise ValueError("You can only cancel your own sessions")

        if session.status not in ("RUNNING", "PAUSED"):
            raise ValueError(
                f"Cannot cancel a session with status '{session.status}'. "
                "Only RUNNING or PAUSED sessions can be cancelled."
            )

        now = datetime.now(timezone.utc)
        if session.status == "RUNNING":
            diff = (now - session.start_time).total_seconds() / 60.0
            session.duration_minutes += int(diff)

        session.end_time = now
        session.status = "CANCELLED"
        session.ended_by = self.current_user_id

        try:
            self.db.flush()
            AuditService.log(
                self.db,
                "task_work_session",
                session.id,
                "CANCEL",
                performed_by=self.current_user_id,
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return self._build_read(session)

    # ── Get active session for current user ───────────────────────────────────

    def get_active_session(self) -> ActiveSessionResponse | None:
        if not self.current_user_id:
            raise ValueError("Current user is not set")

        session = self.db.scalar(
            select(TaskWorkSession).where(
                TaskWorkSession.employee_id == self.current_user_id,
                TaskWorkSession.status == "RUNNING",
            )
        )
        if not session:
            return None

        now = datetime.now(timezone.utc)
        elapsed = int(
            (now - session.start_time).total_seconds() / 60.0
        )

        return ActiveSessionResponse(
            id=session.id,
            task_id=session.task_id,
            project_id=session.project_id,
            session_type=session.session_type,
            start_time=session.start_time,
            elapsed_minutes=elapsed,
            pause_reason=session.pause_reason,
        )

    # ── Get sessions for a task ──────────────────────────────────────────────

    def get_task_sessions(self, task_id: UUID) -> list[WorkSessionRead]:
        sessions = self.db.scalars(
            select(TaskWorkSession)
            .where(TaskWorkSession.task_id == task_id)
            .order_by(TaskWorkSession.start_time.desc())
        ).all()
        return [self._build_read(s) for s in sessions]

    # ── Get my sessions ──────────────────────────────────────────────────────

    def get_my_sessions(
        self,
        date_from: date | None = None,
        date_to: date | None = None,
        status: str | None = None,
        skip: int = 0,
        limit: int = 50,
    ) -> tuple[list[WorkSessionRead], int]:
        if not self.current_user_id:
            raise ValueError("Current user is not set")

        base_q = select(TaskWorkSession).where(
            TaskWorkSession.employee_id == self.current_user_id
        )
        count_q = select(func.count()).select_from(TaskWorkSession).where(
            TaskWorkSession.employee_id == self.current_user_id
        )

        # Apply filters
        if date_from:
            base_q = base_q.where(TaskWorkSession.start_time >= date_from)
            count_q = count_q.where(TaskWorkSession.start_time >= date_from)
        if date_to:
            end_of_day = datetime.combine(
                date_to, datetime.max.time(), tzinfo=timezone.utc
            )
            base_q = base_q.where(TaskWorkSession.start_time <= end_of_day)
            count_q = count_q.where(TaskWorkSession.start_time <= end_of_day)
        if status:
            base_q = base_q.where(TaskWorkSession.status == status)
            count_q = count_q.where(TaskWorkSession.status == status)

        total = self.db.scalar(count_q) or 0
        sessions = self.db.scalars(
            base_q.order_by(TaskWorkSession.start_time.desc())
            .offset(skip)
            .limit(limit)
        ).all()

        return [self._build_read(s) for s in sessions], total

    # ── Daily summary ────────────────────────────────────────────────────────

    def get_daily_summary(
        self,
        employee_id: UUID | None = None,
        summary_date: date | None = None,
    ) -> DailySessionSummary:
        if not self.current_user_id:
            raise ValueError("Current user is not set")

        emp_id = employee_id or self.current_user_id
        the_date = summary_date or datetime.now(timezone.utc).date()

        start_of_day = datetime.combine(the_date, datetime.min.time(), tzinfo=timezone.utc)
        end_of_day = datetime.combine(the_date, datetime.max.time(), tzinfo=timezone.utc)

        sessions = self.db.scalars(
            select(TaskWorkSession).where(
                TaskWorkSession.employee_id == emp_id,
                TaskWorkSession.start_time >= start_of_day,
                TaskWorkSession.start_time <= end_of_day,
            )
        ).all()

        total_session_minutes = sum(
            s.duration_minutes for s in sessions
            if s.status in ("COMPLETED", "CANCELLED", "ABANDONED")
        )

        # Count currently running/paused duration as of now
        now = datetime.now(timezone.utc)
        for s in sessions:
            if s.status == "RUNNING":
                running_diff = int((now - s.start_time).total_seconds() / 60.0)
                total_session_minutes += running_diff
            elif s.status == "PAUSED" and s.end_time:
                # PAUSED sessions: count time up to when they were paused (end_time is set on pause)
                paused_diff = int((s.end_time - s.start_time).total_seconds() / 60.0)
                total_session_minutes += paused_diff

        # Get breaks for this employee on this date
        from app.models.employee_break import EmployeeBreak
        breaks = self.db.scalars(
            select(EmployeeBreak).where(
                EmployeeBreak.employee_id == emp_id,
                EmployeeBreak.date == the_date,
            )
        ).all()
        total_break_minutes = sum(b.duration_minutes for b in breaks)

        net_work_minutes = max(0, total_session_minutes - total_break_minutes)

        return DailySessionSummary(
            date=the_date,
            total_session_minutes=total_session_minutes,
            total_break_minutes=total_break_minutes,
            net_work_minutes=net_work_minutes,
            session_count=len(sessions),
        )

    # ── Get all sessions (admin) ──────────────────────────────────────────────

    def get_all_sessions(
        self,
        employee_id: UUID | None = None,
        task_id: UUID | None = None,
        project_id: UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        status: str | None = None,
        skip: int = 0,
        limit: int = 50,
    ) -> tuple[list[WorkSessionRead], int]:
        base_q = select(TaskWorkSession)
        count_q = select(func.count()).select_from(TaskWorkSession)

        if employee_id:
            base_q = base_q.where(TaskWorkSession.employee_id == employee_id)
            count_q = count_q.where(TaskWorkSession.employee_id == employee_id)
        if task_id:
            base_q = base_q.where(TaskWorkSession.task_id == task_id)
            count_q = count_q.where(TaskWorkSession.task_id == task_id)
        if project_id:
            base_q = base_q.where(TaskWorkSession.project_id == project_id)
            count_q = count_q.where(TaskWorkSession.project_id == project_id)
        if date_from:
            base_q = base_q.where(TaskWorkSession.start_time >= date_from)
            count_q = count_q.where(TaskWorkSession.start_time >= date_from)
        if date_to:
            end_of_day = datetime.combine(
                date_to, datetime.max.time(), tzinfo=timezone.utc
            )
            base_q = base_q.where(TaskWorkSession.start_time <= end_of_day)
            count_q = count_q.where(TaskWorkSession.start_time <= end_of_day)
        if status:
            base_q = base_q.where(TaskWorkSession.status == status)
            count_q = count_q.where(TaskWorkSession.status == status)

        total = self.db.scalar(count_q) or 0
        sessions = self.db.scalars(
            base_q.order_by(TaskWorkSession.start_time.desc())
            .offset(skip)
            .limit(limit)
        ).all()

        return [self._build_read(s) for s in sessions], total

    # ── Crash recovery: find RUNNING sessions on login ────────────────────────
    # Rule 11

    def get_running_sessions(self) -> list[ActiveSessionResponse]:
        if not self.current_user_id:
            raise ValueError("Current user is not set")

        sessions = self.db.scalars(
            select(TaskWorkSession).where(
                TaskWorkSession.employee_id == self.current_user_id,
                TaskWorkSession.status == "RUNNING",
            )
        ).all()

        now = datetime.now(timezone.utc)
        results = []
        for s in sessions:
            elapsed = int((now - s.start_time).total_seconds() / 60.0)
            results.append(
                ActiveSessionResponse(
                    id=s.id,
                    task_id=s.task_id,
                    project_id=s.project_id,
                    session_type=s.session_type,
                    start_time=s.start_time,
                    elapsed_minutes=elapsed,
                    pause_reason=s.pause_reason,
                )
            )
        return results

    # ── Clock-out auto-close ──────────────────────────────────────────────────
    # Rule 7

    def end_current_session_on_clock_out(self) -> str | None:
        if not self.current_user_id:
            raise ValueError("Current user is not set")

        # Close both RUNNING and PAUSED sessions on clock-out.
        sessions = self.db.scalars(
            select(TaskWorkSession).where(
                TaskWorkSession.employee_id == self.current_user_id,
                TaskWorkSession.status.in_(["RUNNING", "PAUSED"]),
            )
        ).all()
        if not sessions:
            return None

        now = datetime.now(timezone.utc)
        closed_id: str | None = None
        try:
            for session in sessions:
                # Only RUNNING sessions accrue additional time up to `now`;
                # PAUSED sessions already had their time counted at pause.
                if session.status == "RUNNING":
                    start = session.start_time
                    if start.tzinfo is None:
                        start = start.replace(tzinfo=timezone.utc)
                    diff = int((now - start).total_seconds() / 60.0)
                    session.duration_minutes += max(0, diff)
                session.end_time = now
                session.status = "ABANDONED"
                session.ended_by = self.current_user_id
                session.pause_reason = "Auto-closed on clock-out"

                AuditService.log(
                    self.db,
                    "task_work_session",
                    session.id,
                    "AUTO_CLOSE_CLOCK_OUT",
                    performed_by=self.current_user_id,
                    new_value={
                        "duration_minutes": session.duration_minutes,
                        "status": "ABANDONED",
                    },
                )
                closed_id = str(session.id)

            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return closed_id

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _get_session_or_raise(self, session_id: UUID) -> TaskWorkSession:
        session = self.db.get(TaskWorkSession, session_id)
        if not session:
            raise ValueError(f"Work session with id {session_id} not found")
        return session

    def _trigger_project_recalc(self, project_id: UUID) -> None:
        """Fire-and-forget project metrics recalculation after session events."""
        import logging
        try:
            ProjectMetricsService.recalculate(self.db, project_id)
            self.db.commit()
        except Exception:
            logging.getLogger(__name__).warning(
                "[WorkSessionService] project_metrics recalc failed for project %s",
                project_id, exc_info=True,
            )

    @staticmethod
    def _elapsed_seconds(start_time: datetime, end_time: datetime) -> float:
        """Compute non-negative elapsed seconds, normalizing naive timestamps to UTC."""
        if start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=timezone.utc)
        if end_time.tzinfo is None:
            end_time = end_time.replace(tzinfo=timezone.utc)
        return max(0.0, (end_time - start_time).total_seconds())

    def _recompute_task_actual_hours(self, task_id: UUID) -> None:
        """Delegate to TimeEntryService so task.actual_hours has one source of truth."""
        from app.services.time_entry_service import TimeEntryService
        TimeEntryService.compute_task_actual_hours(self.db, task_id)

    def _resolve_session_hours(self, session: TaskWorkSession) -> float:
        """Convert a completed session's duration to billable hours (>= 0.01h if >= 1s)."""
        if session.duration_minutes and session.duration_minutes >= 1:
            return max(0.01, round(session.duration_minutes / 60.0, 2))
        if session.start_time and session.end_time:
            elapsed_secs = self._elapsed_seconds(session.start_time, session.end_time)
            if elapsed_secs >= 1.0:
                return max(0.01, round(elapsed_secs / 3600.0, 2))
        return 0.0

    def _generate_time_entry_from_session(self, session: TaskWorkSession) -> None:
        hours = self._resolve_session_hours(session)
        if hours <= 0:
            return

        session_date = business_date(session.start_time)
        session_marker = f"Session: {session.id}"

        # One TimeEntry per (employee_id, task_id, date) is enforced by
        # uq_time_entries_employee_task_date — merge hours when an entry exists.
        existing = self.db.scalar(
            select(TimeEntry).where(
                TimeEntry.employee_id == session.employee_id,
                TimeEntry.task_id == session.task_id,
                TimeEntry.date == session_date,
            )
        )
        if existing:
            existing_desc = existing.description or ""
            if session_marker in existing_desc:
                return
            existing.hours_spent = min(
                24.0, round(float(existing.hours_spent or 0) + hours, 2)
            )
            existing.description = (
                f"{existing_desc} | {session_marker}" if existing_desc else session_marker
            )
            if existing.status == "REJECTED":
                existing.status = "DRAFT"
                existing.rejection_reason = None
            self.db.flush()

            AuditService.log(
                self.db,
                "time_entry",
                existing.id,
                "UPDATE_FROM_SESSION",
                performed_by=self.current_user_id,
                new_value={
                    "session_id": str(session.id),
                    "added_hours": hours,
                    "hours_spent": float(existing.hours_spent),
                },
            )
            return

        entry_type = (
            session.session_type
            if session.session_type in ("REGULAR", "OVERTIME", "CORRECTION")
            else "REGULAR"
        )
        entry = TimeEntry(
            employee_id=session.employee_id,
            task_id=session.task_id,
            project_id=session.project_id,
            date=session_date,
            hours_spent=hours,
            description=session_marker,
            entry_type=entry_type,
            is_billable=True,
            status="DRAFT",
        )
        self.db.add(entry)
        self.db.flush()

        AuditService.log(
            self.db,
            "time_entry",
            entry.id,
            "CREATE_FROM_SESSION",
            performed_by=self.current_user_id,
            new_value={
                "session_id": str(session.id),
                "hours": hours,
            },
        )

    def _build_read(self, session: TaskWorkSession) -> WorkSessionRead:
        return WorkSessionRead(
            id=session.id,
            employee_id=session.employee_id,
            task_id=session.task_id,
            project_id=session.project_id,
            session_type=session.session_type,
            start_time=session.start_time,
            end_time=session.end_time,
            duration_minutes=session.duration_minutes,
            status=session.status,
            started_by=session.started_by,
            ended_by=session.ended_by,
            pause_reason=session.pause_reason,
            remarks=session.remarks,
            created_at=session.created_at,
            updated_at=session.updated_at,
        )
