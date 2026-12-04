import uuid
from datetime import date, datetime, timezone
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.models.employee import Employee
from app.models.project import Project
from app.models.task import Task
from app.models.time_entry import TimeEntry
from app.schemas.time_entry import (
    TimeEntryCreate,
    TimeEntryResponse,
    TimeEntryUpdate,
    TimesheetSummary,
)
from app.services.audit_service import AuditService


class TimeEntryService:
    def __init__(self, db: Session, current_user_id: UUID | None = None):
        self.db = db
        self.current_user_id = current_user_id

    # ── Batch create ────────────────────────────────────────────────────────────

    def create_batch(self, entries: list[TimeEntryCreate]) -> list[TimeEntryResponse]:
        if not self.current_user_id:
            raise ValueError("Current user is not set")

        seen_keys: set[tuple[uuid.UUID, uuid.UUID, date]] = set()
        results: list[TimeEntryResponse] = []
        for data in entries:
            employee_id = data.employee_id if data.employee_id else self.current_user_id
            if employee_id != self.current_user_id:
                raise ValueError("You can only create time entries for yourself")

            key = (employee_id, data.task_id, data.date)
            if key in seen_keys:
                raise ValueError(f"Duplicate entry in batch for task {data.task_id} on {data.date}")
            seen_keys.add(key)

            duplicate_exists = self.db.scalar(
                select(func.count()).select_from(TimeEntry).where(
                    TimeEntry.employee_id == employee_id,
                    TimeEntry.task_id == data.task_id,
                    TimeEntry.date == data.date,
                )
            ) or 0
            if duplicate_exists > 0:
                raise ValueError("Time entry already exists for this task and date")

            employee = self.db.get(Employee, employee_id)
            if not employee:
                raise ValueError("Referenced employee not found")

            task = self.db.get(Task, data.task_id)
            if not task:
                raise ValueError("Referenced task not found")
            if not task.is_active:
                raise ValueError("Cannot log time against an inactive task")

            project_id = task.project_id
            project = self.db.get(Project, project_id)
            if not project:
                raise ValueError("Referenced project not found")

            entry = TimeEntry(
                employee_id=employee_id,
                task_id=data.task_id,
                project_id=project_id,
                date=data.date,
                hours_spent=data.hours_spent,
                description=data.description,
                entry_type=data.entry_type,
                is_billable=data.is_billable,
                status="DRAFT",
            )
            self.db.add(entry)
            try:
                self.db.flush()
            except IntegrityError:
                # Unique(employee_id, task_id, date) constraint — race with a
                # concurrent insert that slipped past the app-level pre-check.
                self.db.rollback()
                raise ValueError("Time entry already exists for this task and date")

            results.append(self._build_response(entry))

        try:
            touched_task_ids = {e.task_id for e in entries}
            for tid in touched_task_ids:
                self._recompute_task_actual_hours(tid)

            AuditService.log(
                self.db, "time_entry", None, "BATCH_CREATE",
                performed_by=self.current_user_id,
                new_value={"count": len(entries), "task_ids": [str(t) for t in touched_task_ids]},
            )

            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return results

    # ── Read ───────────────────────────────────────────────────────────────────

    def get_all(
        self,
        skip: int = 0,
        limit: int = 50,
        employee_id: UUID | None = None,
        task_id: UUID | None = None,
        project_id: UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        status: str | None = None,
    ) -> tuple[list[TimeEntryResponse], int]:
        base_q = (
            select(TimeEntry)
            .options(
                joinedload(TimeEntry.employee),
                joinedload(TimeEntry.task),
                joinedload(TimeEntry.project),
                joinedload(TimeEntry.approver),
            )
        )
        count_q = select(func.count()).select_from(TimeEntry)

        filters = self._build_filters(employee_id, task_id, project_id, date_from, date_to, status)
        for f in filters:
            base_q = base_q.where(f)
            count_q = count_q.where(f)

        total = self.db.scalar(count_q) or 0
        entries = self.db.scalars(
            base_q.order_by(TimeEntry.date.desc(), TimeEntry.created_at.desc())
            .offset(skip)
            .limit(limit)
        ).unique().all()

        return [self._build_response(e) for e in entries], total

    def get_by_id(self, id: UUID) -> TimeEntryResponse:
        entry = self._fetch_entry(id)
        if not entry:
            raise ValueError("Time entry not found")
        return self._build_response(entry)

    # ── Create ─────────────────────────────────────────────────────────────────

    def create(self, data: TimeEntryCreate) -> TimeEntryResponse:
        # Resolve employee_id — only allow creating entries for yourself
        employee_id = data.employee_id if data.employee_id else self.current_user_id
        if not employee_id:
            raise ValueError("employee_id is required")
        if employee_id != self.current_user_id:
            raise ValueError("You can only create time entries for yourself")

        # Validate employee exists
        employee = self.db.get(Employee, employee_id)
        if not employee:
            raise ValueError(f"Employee with id {employee_id} not found")

        # Validate task exists
        task = self.db.get(Task, data.task_id)
        if not task:
            raise ValueError(f"Task with id {data.task_id} not found")
        if not task.is_active:
            raise ValueError("Cannot log time against an inactive task")

        # project_id is denormalized from the task
        project_id = task.project_id

        # Validate project exists
        project = self.db.get(Project, project_id)
        if not project:
            raise ValueError(f"Project with id {project_id} not found")

        # Warn on duplicate (same employee + task + date) — allowed but noted
        duplicate_exists = self.db.scalar(
            select(func.count()).select_from(TimeEntry).where(
                TimeEntry.employee_id == employee_id,
                TimeEntry.task_id == data.task_id,
                TimeEntry.date == data.date,
            )
        ) or 0

        entry = TimeEntry(
            employee_id=employee_id,
            task_id=data.task_id,
            project_id=project_id,
            date=data.date,
            hours_spent=data.hours_spent,
            description=data.description,
            entry_type=data.entry_type,
            is_billable=data.is_billable,
            status="DRAFT",
        )
        self.db.add(entry)
        try:
            self.db.flush()  # surface the Unique(employee_id, task_id, date) violation here
        except IntegrityError:
            # Race with a concurrent insert that slipped past the pre-check above.
            self.db.rollback()
            raise ValueError("Time entry already exists for this task and date")

        try:
            self._recompute_task_actual_hours(task.id)

            AuditService.log(
                self.db, "time_entry", entry.id, "CREATE",
                performed_by=self.current_user_id,
                new_value={
                    "employee_id": str(employee_id),
                    "task_id": str(data.task_id),
                    "project_id": str(project_id),
                    "date": str(data.date),
                    "hours_spent": float(data.hours_spent),
                    "entry_type": data.entry_type,
                    "duplicate_warning": duplicate_exists > 0,
                },
            )

            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return self._build_response(self._fetch_entry(entry.id))

    # ── Update ─────────────────────────────────────────────────────────────────

    def update(self, id: UUID, data: TimeEntryUpdate) -> TimeEntryResponse:
        entry = self._fetch_entry(id)
        if not entry:
            raise ValueError("Time entry not found")

        if entry.status != "DRAFT":
            raise ValueError(
                f"Only DRAFT entries can be updated. Current status: {entry.status}"
            )

        # Ownership check — only the owner can update their own entry
        if entry.employee_id != self.current_user_id:
            raise ValueError("You can only update your own time entries")

        update_data = data.model_dump(exclude_unset=True)
        if not update_data:
            return self._build_response(entry)

        old_values = {k: getattr(entry, k, None) for k in update_data}

        for key, value in update_data.items():
            setattr(entry, key, value)

        try:
            self._recompute_task_actual_hours(entry.task_id)

            AuditService.log(
                self.db, "time_entry", id, "UPDATE",
                performed_by=self.current_user_id,
                old_value=old_values,
                new_value=update_data,
            )

            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return self._build_response(self._fetch_entry(id))

    # ── Delete ─────────────────────────────────────────────────────────────────

    def delete(self, id: UUID) -> None:
        entry = self._fetch_entry(id)
        if not entry:
            raise ValueError("Time entry not found")

        # Ownership check
        if entry.employee_id != self.current_user_id:
            raise ValueError("You can only delete your own time entries")

        if entry.status not in ("DRAFT", "REJECTED"):
            raise ValueError(
                f"Only DRAFT or REJECTED entries can be deleted. Current status: {entry.status}"
            )

        task_id = entry.task_id

        try:
            AuditService.log(
                self.db, "time_entry", id, "DELETE",
                performed_by=self.current_user_id,
                old_value={
                    "employee_id": str(entry.employee_id),
                    "task_id": str(task_id),
                    "date": str(entry.date),
                    "hours_spent": float(entry.hours_spent),
                    "status": entry.status,
                },
            )

            self.db.delete(entry)
            self.db.flush()
            self._recompute_task_actual_hours(task_id)

            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    # ── Submit ─────────────────────────────────────────────────────────────────

    def submit(self, id: UUID) -> TimeEntryResponse:
        entry = self._fetch_entry(id)
        if not entry:
            raise ValueError("Time entry not found")

        # Ownership check
        if entry.employee_id != self.current_user_id:
            raise ValueError("You can only submit your own time entries")

        if entry.status not in ("DRAFT", "REJECTED"):
            raise ValueError(
                f"Only DRAFT or REJECTED entries can be submitted. Current status: {entry.status}"
            )

        entry.submitted_at = datetime.now(timezone.utc)

        # Trigger Approval Engine if active workflow exists for time sheets
        from app.services.approval_service import ApprovalService
        approval_svc = ApprovalService(self.db, self.current_user_id)

        try:
            flow_status = approval_svc.initialize_approval_flow("TIME SHEET", entry.id, entry.employee_id)
            if flow_status == "APPROVED":
                entry.status = "APPROVED"
                entry.approved_by = self.current_user_id
                entry.approved_at = datetime.now(timezone.utc)
            else:
                entry.status = "SUBMITTED"
        except ValueError:
            # Fallback if no active workflow configured for time sheets
            entry.status = "SUBMITTED"

        try:
            self._recompute_task_actual_hours(entry.task_id)

            AuditService.log(
                self.db, "time_entry", id, "SUBMIT",
                performed_by=self.current_user_id,
                new_value={"status": entry.status, "submitted_at": str(entry.submitted_at)},
            )

            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return self._build_response(self._fetch_entry(id))

    # ── Approve ────────────────────────────────────────────────────────────────

    def approve(self, id: UUID, approved_by_id: UUID, adjusted_hours: float | None = None) -> TimeEntryResponse:
        entry = self._fetch_entry(id)
        if not entry:
            raise ValueError("Time entry not found")

        if entry.status != "SUBMITTED":
            raise ValueError(
                f"Only SUBMITTED entries can be approved. Current status: {entry.status}"
            )

        if adjusted_hours is not None and adjusted_hours > 0:
            entry.hours_spent = adjusted_hours

        entry.status = "APPROVED"
        entry.approved_by = approved_by_id
        entry.approved_at = datetime.now(timezone.utc)
        entry.rejection_reason = None

        try:
            # Recompute to reflect approved status in task hours
            self._recompute_task_actual_hours(entry.task_id)

            AuditService.log(
                self.db, "time_entry", id, "APPROVE",
                performed_by=approved_by_id,
                new_value={
                    "status": "APPROVED",
                    "approved_by": str(approved_by_id),
                    "approved_at": str(entry.approved_at),
                    "hours_spent": float(entry.hours_spent),
                },
            )

            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return self._build_response(self._fetch_entry(id))

    # ── Reject ─────────────────────────────────────────────────────────────────

    def reject(self, id: UUID, reason: str, rejected_by_id: UUID, adjusted_hours: float | None = None) -> TimeEntryResponse:
        entry = self._fetch_entry(id)
        if not entry:
            raise ValueError("Time entry not found")

        if entry.status not in ("SUBMITTED", "APPROVED"):
            raise ValueError(
                f"Only SUBMITTED or APPROVED entries can be rejected. Current status: {entry.status}"
            )

        old_status = entry.status

        # If manager specifies approved/adjusted hours during rejection/review
        if adjusted_hours is not None and adjusted_hours > 0:
            entry.hours_spent = adjusted_hours
            entry.status = "APPROVED"  # Partial approval with adjusted hours
            entry.approved_by = rejected_by_id
            entry.approved_at = datetime.now(timezone.utc)
            entry.rejection_reason = f"Adjusted by manager: {reason}"
        else:
            entry.status = "REJECTED"
            entry.rejection_reason = reason

        try:
            self._recompute_task_actual_hours(entry.task_id)

            AuditService.log(
                self.db, "time_entry", id, "REJECT",
                performed_by=rejected_by_id,
                old_value={"status": old_status},
                new_value={
                    "status": entry.status,
                    "rejection_reason": entry.rejection_reason,
                    "hours_spent": float(entry.hours_spent),
                },
            )

            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        return self._build_response(self._fetch_entry(id))

    # ── Timesheet summary ──────────────────────────────────────────────────────

    def get_timesheet_summary(
        self, employee_id: UUID, date_from: date, date_to: date
    ) -> TimesheetSummary:
        employee = self.db.get(Employee, employee_id)
        if not employee:
            raise ValueError(f"Employee with id {employee_id} not found")

        entries = self.db.scalars(
            select(TimeEntry)
            .options(
                joinedload(TimeEntry.task),
                joinedload(TimeEntry.project),
            )
            .where(
                TimeEntry.employee_id == employee_id,
                TimeEntry.date >= date_from,
                TimeEntry.date <= date_to,
            )
        ).unique().all()

        total_hours = sum(float(e.hours_spent) for e in entries)
        billable_hours = sum(float(e.hours_spent) for e in entries if e.is_billable)
        approved_hours = sum(float(e.hours_spent) for e in entries if e.status == "APPROVED")

        # Aggregate by project
        project_map: dict[uuid.UUID, dict] = {}
        for e in entries:
            pid = e.project_id
            project_name = (
                getattr(e.project, "name", None) if e.project else None
            ) or str(pid)
            if pid not in project_map:
                project_map[pid] = {
                    "project_id": str(pid),
                    "project_name": project_name,
                    "hours": 0.0,
                }
            project_map[pid]["hours"] = round(
                project_map[pid]["hours"] + float(e.hours_spent), 2
            )

        # Aggregate by task
        task_map: dict[uuid.UUID, dict] = {}
        for e in entries:
            tid = e.task_id
            task_code = getattr(e.task, "task_code", None) if e.task else None
            task_title = getattr(e.task, "title", None) if e.task else None
            if tid not in task_map:
                task_map[tid] = {
                    "task_id": str(tid),
                    "task_code": task_code,
                    "task_title": task_title,
                    "hours": 0.0,
                }
            task_map[tid]["hours"] = round(
                task_map[tid]["hours"] + float(e.hours_spent), 2
            )

        employee_name = f"{employee.first_name} {employee.last_name}"

        return TimesheetSummary(
            employee_id=employee_id,
            employee_name=employee_name,
            period_start=date_from,
            period_end=date_to,
            total_hours=round(total_hours, 2),
            billable_hours=round(billable_hours, 2),
            approved_hours=round(approved_hours, 2),
            by_project=list(project_map.values()),
            by_task=list(task_map.values()),
        )

    def get_my_timesheet(self, date_from: date, date_to: date) -> TimesheetSummary:
        if not self.current_user_id:
            raise ValueError("Current user is not set")
        return self.get_timesheet_summary(self.current_user_id, date_from, date_to)

    # ── Internal helpers ───────────────────────────────────────────────────────

    @staticmethod
    def compute_task_actual_hours(db: Session, task_id: UUID) -> Task | None:
        """Recompute task.actual_hours from all non-REJECTED time entries.

        Single source of truth shared by TimeEntryService and WorkSessionService.
        Counts DRAFT, SUBMITTED, and APPROVED entries (excludes REJECTED) so
        both logged timesheets and completed work sessions reflect immediately
        on the task while still deducting rejected entries.
        """
        total = db.scalar(
            select(func.coalesce(func.sum(TimeEntry.hours_spent), 0)).where(
                TimeEntry.task_id == task_id,
                TimeEntry.status.not_in(["REJECTED"]),
            )
        ) or 0

        task = db.get(Task, task_id)
        if task:
            task.actual_hours = round(float(total), 2)
            db.flush()
        return task

    def _recompute_task_actual_hours(self, task_id: UUID) -> None:
        """Recompute task.actual_hours from non-REJECTED time entries and
        cascade to project metrics."""
        task = self.compute_task_actual_hours(self.db, task_id)
        if task:
            self._trigger_project_recalc(task.project_id)

    def _trigger_project_recalc(self, project_id: UUID) -> None:
        import logging
        try:
            from app.services.project_metrics_service import ProjectMetricsService
            ProjectMetricsService.recalculate(self.db, project_id)
            self.db.flush()  # Changed from db.commit() - callers own the transaction boundary
        except Exception:
            # Do NOT swallow: a failed metrics recalc means the task/project
            # state is inconsistent. Log and re-raise so the caller's
            # try/except rolls back the whole transaction and never presents
            # success on stale metrics.
            logging.getLogger(__name__).error(
                "[TimeEntryService] project_metrics recalc failed for project %s",
                project_id, exc_info=True,
            )
            raise

    def _fetch_entry(self, id: UUID) -> TimeEntry | None:
        return self.db.scalars(
            select(TimeEntry)
            .options(
                joinedload(TimeEntry.employee),
                joinedload(TimeEntry.task),
                joinedload(TimeEntry.project),
                joinedload(TimeEntry.approver),
            )
            .where(TimeEntry.id == id)
        ).unique().first()

    def _build_filters(
        self,
        employee_id: UUID | None,
        task_id: UUID | None,
        project_id: UUID | None,
        date_from: date | None,
        date_to: date | None,
        status: str | None,
    ) -> list:
        filters = []
        if employee_id:
            filters.append(TimeEntry.employee_id == employee_id)
        if task_id:
            filters.append(TimeEntry.task_id == task_id)
        if project_id:
            filters.append(TimeEntry.project_id == project_id)
        if date_from:
            filters.append(TimeEntry.date >= date_from)
        if date_to:
            filters.append(TimeEntry.date <= date_to)
        if status:
            filters.append(TimeEntry.status == status)
        return filters

    def _build_response(self, entry: TimeEntry) -> TimeEntryResponse:
        employee_name = employee_code = None
        if entry.employee:
            employee_name = f"{entry.employee.first_name} {entry.employee.last_name}"
            employee_code = entry.employee.employee_code

        task_code = task_title = None
        if entry.task:
            task_code = entry.task.task_code
            task_title = entry.task.title

        project_name = None
        if entry.project:
            project_name = getattr(entry.project, "name", None)

        approved_by_name = None
        if entry.approved_by:
            approver = self.db.get(Employee, entry.approved_by)
            if approver:
                approved_by_name = f"{approver.first_name} {approver.last_name}"

        return TimeEntryResponse(
            id=entry.id,
            employee_id=entry.employee_id,
            employee_name=employee_name,
            employee_code=employee_code,
            task_id=entry.task_id,
            task_code=task_code,
            task_title=task_title,
            project_id=entry.project_id,
            project_name=project_name,
            date=entry.date,
            hours_spent=float(entry.hours_spent),
            description=entry.description,
            entry_type=entry.entry_type,
            is_billable=entry.is_billable,
            status=entry.status,
            submitted_at=entry.submitted_at,
            approved_by=entry.approved_by,
            approved_by_name=approved_by_name,
            approved_at=entry.approved_at,
            rejection_reason=entry.rejection_reason,
            created_at=entry.created_at,
        )

    # ── Batch Weekly Submission/Approval ────────────────────────────────────────

    def submit_week(self, date_from: date, date_to: date) -> int:
        if not self.current_user_id:
            raise ValueError("Current user is not set")
        
        # Select all DRAFT or REJECTED time entries for this user in this week range
        entries = self.db.scalars(
            select(TimeEntry).where(
                TimeEntry.employee_id == self.current_user_id,
                TimeEntry.date >= date_from,
                TimeEntry.date <= date_to,
                TimeEntry.status.in_(["DRAFT", "REJECTED"])
            )
        ).all()
        
        now = datetime.now(timezone.utc)
        count = 0
        from app.services.approval_service import ApprovalService
        approval_svc = ApprovalService(self.db, self.current_user_id)

        for entry in entries:
            entry.submitted_at = now
            try:
                flow_status = approval_svc.initialize_approval_flow("TIME SHEET", entry.id, entry.employee_id)
                if flow_status == "APPROVED":
                    entry.status = "APPROVED"
                    entry.approved_by = self.current_user_id
                    entry.approved_at = now
                else:
                    entry.status = "SUBMITTED"
            except ValueError:
                entry.status = "SUBMITTED"
            count += 1
            
        if count > 0:
            try:
                task_ids = {entry.task_id for entry in entries}
                for tid in task_ids:
                    self._recompute_task_actual_hours(tid)

                AuditService.log(
                    self.db, "time_entry", self.current_user_id, "BATCH_SUBMIT_WEEK",
                    performed_by=self.current_user_id,
                    new_value={"date_from": str(date_from), "date_to": str(date_to), "count": count}
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return count

    def approve_week(self, employee_id: UUID, date_from: date, date_to: date) -> int:
        if not self.current_user_id:
            raise ValueError("Current user is not set")
            
        # Select all SUBMITTED time entries for the employee in this week range
        entries = self.db.scalars(
            select(TimeEntry).where(
                TimeEntry.employee_id == employee_id,
                TimeEntry.date >= date_from,
                TimeEntry.date <= date_to,
                TimeEntry.status == "SUBMITTED"
            )
        ).all()
        
        now = datetime.now(timezone.utc)
        count = 0
        for entry in entries:
            entry.status = "APPROVED"
            entry.approved_by = self.current_user_id
            entry.approved_at = now
            entry.rejection_reason = None
            count += 1
            
        if count > 0:
            try:
                # Recompute hours for all touched tasks
                task_ids = {entry.task_id for entry in entries}
                for tid in task_ids:
                    self._recompute_task_actual_hours(tid)

                AuditService.log(
                    self.db, "time_entry", employee_id, "BATCH_APPROVE_WEEK",
                    performed_by=self.current_user_id,
                    new_value={"employee_id": str(employee_id), "date_from": str(date_from), "date_to": str(date_to), "count": count}
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return count

    def reject_week(self, employee_id: UUID, date_from: date, date_to: date, reason: str | None = None) -> int:
        if not self.current_user_id:
            raise ValueError("Current user is not set")
            
        # Select all SUBMITTED time entries for the employee in this week range
        entries = self.db.scalars(
            select(TimeEntry).where(
                TimeEntry.employee_id == employee_id,
                TimeEntry.date >= date_from,
                TimeEntry.date <= date_to,
                TimeEntry.status == "SUBMITTED"
            )
        ).all()
        
        count = 0
        for entry in entries:
            entry.status = "REJECTED"
            entry.rejection_reason = reason
            count += 1
            
        if count > 0:
            try:
                # Recompute hours for all touched tasks
                task_ids = {entry.task_id for entry in entries}
                for tid in task_ids:
                    self._recompute_task_actual_hours(tid)

                AuditService.log(
                    self.db, "time_entry", employee_id, "BATCH_REJECT_WEEK",
                    performed_by=self.current_user_id,
                    new_value={"employee_id": str(employee_id), "date_from": str(date_from), "date_to": str(date_to), "count": count, "reason": reason}
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return count
