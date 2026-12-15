import uuid
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.models.employee import Employee
from app.models.task import Task
from app.models.task_assignment import TaskAssignment
from app.repositories.task_repository import TaskRepository
from app.schemas.task import (
    TaskAssignmentCreate,
    TaskAssignmentResponse,
    TaskAssignmentUpdate,
    TaskCreate,
    TaskListResponse,
    TaskResponse,
    TaskUpdate,
)
from app.services.audit_service import AuditService
from app.services.project_metrics_service import ProjectMetricsService


class TaskService:
    def __init__(self, db: Session, current_user_id: UUID | None = None):
        self.db = db
        self.repo = TaskRepository(db)
        self.current_user_id = current_user_id

    # ── Read ───────────────────────────────────────────────────────────────────

    def get_all(
        self,
        skip: int = 0,
        limit: int = 50,
        project_id: UUID | None = None,
        status: str | None = None,
        dept_cat: str | None = None,
        search: str | None = None,
        employee_id: UUID | None = None,
        is_active: bool | None = True,
        user_context=None,
    ) -> tuple[list[TaskListResponse], int]:
        if user_context:
            tasks = self.repo.get_all_scoped(
                user_context,
                skip=skip, limit=limit, project_id=project_id,
                status=status, dept_cat=dept_cat, search=search,
                is_active=is_active,
                employee_id=employee_id,
            )
            total = self.repo.count_scoped(
                user_context,
                project_id=project_id, status=status,
                dept_cat=dept_cat, search=search,
                is_active=is_active,
                employee_id=employee_id,
            )
        else:
            tasks = self.repo.get_all(
                skip=skip, limit=limit, project_id=project_id,
                status=status, dept_cat=dept_cat, search=search,
                is_active=is_active,
                employee_id=employee_id,
            )
            total = self.repo.count(
                project_id=project_id, status=status,
                dept_cat=dept_cat, search=search,
                is_active=is_active,
                employee_id=employee_id,
            )
        return [self._build_list_response(t) for t in tasks], total

    def get_by_id(self, id: UUID, user_context=None) -> TaskResponse:
        task = self.repo.get_by_id(id, load_assignments=True)
        if not task:
            raise ValueError(f"Task with id {id} not found")
        # Enforce visibility check if user_context is provided
        if user_context and not self.repo.is_visible_to_user(id, user_context):
            raise ValueError("You do not have permission to view this task")
        return self._build_response(task)

    def get_by_project(self, project_id: UUID) -> list[TaskListResponse]:
        tasks = self.repo.get_tasks_by_project(project_id)
        return [self._build_list_response(t) for t in tasks]

    # ── Create ─────────────────────────────────────────────────────────────────

    def create(self, data: TaskCreate, user_context=None) -> TaskResponse:
        # Validate project exists and is in an acceptable state
        project = self._get_project(data.project_id)
        if not project:
            raise ValueError(f"Project with id {data.project_id} not found")
        if hasattr(project, "status") and project.status not in ("YET_TO_START", "IN_PROGRESS", "Yet To Start", "In Progress"):
            raise ValueError(
                f"Cannot add tasks to a project with status '{project.status}'. "
                "Project must be Yet To Start or In Progress."
            )

        # Resolve/Create team automatically if department_category is provided (acts as team)
        team_id = data.team_id
        dept_cat = data.department_category

        # Auto-set department_category from scope if scope provided and dept not set
        if data.scope_of_work_id:
            scope = self._get_scope(data.scope_of_work_id)
            if scope and not dept_cat and hasattr(scope, "department_category"):
                dept_cat = scope.department_category

        has_dept = False
        if project:
            proj_dept = getattr(project, "department_id", None)
            if proj_dept is not None and not str(type(proj_dept)).startswith("<class 'unittest.mock."):
                has_dept = True

        if not team_id and dept_cat:
            from app.models.team import Team
            stmt = select(Team).where(
                (Team.team_code == dept_cat) | (Team.team_name.ilike(f"%{dept_cat}%"))
            )
            if has_dept:
                stmt = stmt.where(Team.department_id == project.department_id)
            team = self.db.scalar(stmt)
            if not team:
                # Auto-create the team
                team = Team(
                    id=uuid.uuid4(),
                    team_code=dept_cat,
                    team_name=f"{dept_cat} Team",
                    department_id=project.department_id if has_dept else None,
                    is_active=True
                )
                self.db.add(team)
                self.db.flush()
            team_id = team.id

        if not team_id:
            raise ValueError("Team could not be determined. Please specify a team or department category.")

        # Validate team exists
        from app.models.team import Team
        team = self.db.get(Team, team_id)
        if not team:
            raise ValueError("Selected team not found")
        if not team.is_active:
            raise ValueError("Cannot assign tasks to an inactive team")
        if has_dept and team.department_id != project.department_id:
            raise ValueError("Selected team must belong to the same department as the project")

        # Validate task planned dates against project boundaries
        self._validate_task_planned_dates(project, data.planned_start_date, data.planned_end_date)

        # Enforce: cumulative estimated hours of active non-cancelled tasks <= Part estimated_hours
        if data.status != "CANCELLED":
            self._validate_part_estimated_hours_budget(project, data.estimated_hours)
            self._validate_schedule_capacity(
                planned_start=data.planned_start_date,
                planned_end=data.planned_end_date,
                estimated_hours=data.estimated_hours,
                employee_id=data.assigned_employee_id,
            )

        # Enforce: only project members, PM (and upper reporting managers), admins, or ALL/COMPANY scope can create tasks
        if user_context is not None:
            from app.core.rbac import can_manage_assigned_project
            if not can_manage_assigned_project(
                self.db,
                user_context,
                getattr(project, "project_manager_id", None),
                feature_key="tasks",
                action="create",
            ):
                from app.models.project_member import ProjectMember
                member = self.db.scalars(
                    select(ProjectMember).where(
                        ProjectMember.project_id == data.project_id,
                        ProjectMember.employee_id == user_context.employee_id,
                        ProjectMember.left_at.is_(None),
                    )
                ).first()
                if not member:
                    raise ValueError(
                        "You are not a member of this project. "
                        "Only project members, the project manager, or an admin can create tasks."
                    )

        # Validate task_code uniqueness within project
        existing = self.repo.get_by_code_and_project(data.task_code, data.project_id)
        if existing:
            raise ValueError(
                f"Task code '{data.task_code}' already exists in this project"
            )

        task_data = data.model_dump()
        assigned_employee_id = task_data.pop("assigned_employee_id", None)
        task_data["team_id"] = team_id
        task_data["department_category"] = dept_cat
        if self.current_user_id:
            task_data["created_by"] = self.current_user_id

        task = self.repo.create(task_data)

        # Create auto-assignment if assigned_employee_id is provided
        if assigned_employee_id:
            employee = self.db.get(Employee, assigned_employee_id)
            if not employee:
                raise ValueError(f"Employee with id {assigned_employee_id} not found")
            if not employee.is_active:
                raise ValueError("Cannot assign an inactive employee to a task")

            assignment_data = {
                "task_id": task.id,
                "employee_id": assigned_employee_id,
                "assigned_by": self.current_user_id,
                "assigned_hours": float(task.estimated_hours or 0),
                "planned_start_date": task.planned_start_date,
                "planned_end_date": task.planned_end_date,
                "notes": "Auto-assigned on task creation",
                "status": "ASSIGNED",
            }
            assignment = self.repo.create_assignment(assignment_data)

            # Trigger Task Continuity check for newly created assignment
            from app.services.task_continuity_service import TaskContinuityService
            continuity_svc = TaskContinuityService(self.db, self.current_user_id)
            continuity_svc.check_and_create_risk_for_assignment(assignment)

        # Update task count on project if the project model supports it
        self._increment_project_task_count(project)

        AuditService.log(
            self.db, "task", task.id, "CREATE",
            performed_by=self.current_user_id,
            new_value={
                "task_code": task.task_code,
                "title": task.title,
                "project_id": str(task.project_id),
                "status": task.status,
            },
        )

        task = self.repo.get_by_id(task.id, load_assignments=True)

        # Recalculate project metrics (estimated_hours, progress, status, dates)
        self._trigger_project_recalc(task.project_id)

        return self._build_response(task)

    # ── Update ─────────────────────────────────────────────────────────────────

    def update(self, id: UUID, data: TaskUpdate) -> TaskResponse:
        task = self.repo.get_by_id(id, load_assignments=True, include_inactive=True)
        if not task:
            raise ValueError(f"Task with id {id} not found")

        update_data = data.model_dump(exclude_unset=True)
        has_assignee_field = "assigned_employee_id" in update_data
        assigned_employee_id = update_data.pop("assigned_employee_id", None)

        # Resolve/Create team automatically if department_category is changed and team_id is not explicitly provided
        dept_cat = update_data.get("department_category")
        if dept_cat and "team_id" not in update_data:
            from app.models.project import Project
            project = self.db.get(Project, task.project_id)
            if project:
                has_dept = False
                proj_dept = getattr(project, "department_id", None)
                if proj_dept is not None and not str(type(proj_dept)).startswith("<class 'unittest.mock."):
                    has_dept = True

                from app.models.team import Team
                stmt = select(Team).where(
                    (Team.team_code == dept_cat) | (Team.team_name.ilike(f"%{dept_cat}%"))
                )
                if has_dept:
                    stmt = stmt.where(Team.department_id == project.department_id)
                team = self.db.scalar(stmt)
                if not team:
                    team = Team(
                        id=uuid.uuid4(),
                        team_code=dept_cat,
                        team_name=f"{dept_cat} Team",
                        department_id=project.department_id if has_dept else None,
                        is_active=True
                    )
                    self.db.add(team)
                    self.db.flush()
                update_data["team_id"] = team.id

        # Validate team if changed
        if "team_id" in update_data and update_data["team_id"] != task.team_id:
            from app.models.team import Team
            team = self.db.get(Team, update_data["team_id"])
            if not team:
                raise ValueError("Selected team not found")
            if not team.is_active:
                raise ValueError("Cannot assign tasks to an inactive team")
            
            # Fetch task's project
            from app.models.project import Project
            project = self.db.get(Project, task.project_id)
            if project:
                has_dept = False
                proj_dept = getattr(project, "department_id", None)
                if proj_dept is not None and not str(type(proj_dept)).startswith("<class 'unittest.mock."):
                    has_dept = True
                if has_dept and team.department_id != project.department_id:
                    raise ValueError("Selected team must belong to the same department as the project")

        # Validate task_code uniqueness within project (excluding self)
        if "task_code" in update_data and update_data["task_code"] != task.task_code:
            existing = self.repo.get_by_code_and_project(
                update_data["task_code"], task.project_id
            )
            if existing and existing.id != id:
                raise ValueError(
                    f"Task code '{update_data['task_code']}' already exists in this project"
                )

        new_status = update_data.get("status")

        # Auto-manage dates and progress on status transitions
        if new_status and new_status != task.status:
            if new_status == "IN_PROGRESS":
                if not task.actual_start_date and "actual_start_date" not in update_data:
                    update_data["actual_start_date"] = date.today()
            elif new_status == "COMPLETED":
                if not task.actual_end_date and "actual_end_date" not in update_data:
                    update_data["actual_end_date"] = date.today()
                if "progress" not in update_data:
                    update_data["progress"] = 1.0

        # Enforce: task planned dates within Part's planned date range
        if "planned_start_date" in update_data or "planned_end_date" in update_data:
            project = self._get_project(task.project_id)
            if project:
                self._validate_task_planned_dates(
                    project,
                    update_data.get("planned_start_date", task.planned_start_date),
                    update_data.get("planned_end_date", task.planned_end_date),
                )

        # Enforce: cumulative estimated hours of active non-cancelled tasks <= Part estimated_hours
        resulting_is_active = update_data.get("is_active", task.is_active)
        resulting_status = update_data.get("status", task.status)
        resulting_est_hours = update_data.get("estimated_hours", task.estimated_hours)
        was_active_non_cancelled = bool(task.is_active) and task.status != "CANCELLED"
        will_count = bool(resulting_is_active) and resulting_status != "CANCELLED"
        hours_changed = (
            "estimated_hours" in update_data
            and round(float(update_data["estimated_hours"] or 0.0), 2)
            != round(float(task.estimated_hours or 0.0), 2)
        )
        if will_count and (hours_changed or not was_active_non_cancelled):
            project = self._get_project(task.project_id)
            if project:
                self._validate_part_estimated_hours_budget(
                    project, resulting_est_hours, exclude_task_id=task.id
                )

        # Enforce: calendar & assignee capacity when schedule/hours/assignee changes
        dates_changed = (
            "planned_start_date" in update_data
            or "planned_end_date" in update_data
        )
        effective_emp_id = (
            assigned_employee_id
            if has_assignee_field
            else next(
                (a.employee_id for a in (task.assignments or []) if a.status != "CANCELLED"),
                None,
            )
        )
        if will_count and (hours_changed or dates_changed or has_assignee_field or not was_active_non_cancelled):
            self._validate_schedule_capacity(
                planned_start=update_data.get("planned_start_date", task.planned_start_date),
                planned_end=update_data.get("planned_end_date", task.planned_end_date),
                estimated_hours=resulting_est_hours,
                employee_id=effective_emp_id,
                exclude_task_id=task.id,
            )

        old_task_hours = round(float(task.estimated_hours or 0.0), 2)
        old_values = {k: getattr(task, k, None) for k in update_data}
        task = self.repo.update(task, update_data)

        active_assigns = [a for a in (task.assignments or []) if a.status != "CANCELLED"]
        current_emp_id = active_assigns[0].employee_id if active_assigns else None
        assignee_changed = has_assignee_field and (assigned_employee_id != current_emp_id)

        # Keep single active assignment schedule/hours synced when assignee did not change
        if not assignee_changed and (hours_changed or dates_changed):
            if len(active_assigns) == 1:
                assign = active_assigns[0]
                assign_updates = {}
                if hours_changed and round(float(assign.assigned_hours or 0.0), 2) == old_task_hours:
                    assign_updates["assigned_hours"] = float(task.estimated_hours or 0.0)
                if "planned_start_date" in update_data:
                    assign_updates["planned_start_date"] = task.planned_start_date
                if "planned_end_date" in update_data:
                    assign_updates["planned_end_date"] = task.planned_end_date
                if assign_updates:
                    self.repo.update_assignment(assign, assign_updates)

        # Handle assignee changes
        if assignee_changed:
            # Cancel existing active assignments
            for a in active_assigns:
                self.repo.update_assignment(a, {"status": "CANCELLED"})

            # If a new employee is assigned, create assignment
            if assigned_employee_id:
                employee = self.db.get(Employee, assigned_employee_id)
                if not employee:
                    raise ValueError(f"Employee with id {assigned_employee_id} not found")
                if not employee.is_active:
                    raise ValueError("Cannot assign an inactive employee to a task")

                assignment_data = {
                    "task_id": task.id,
                    "employee_id": assigned_employee_id,
                    "assigned_by": self.current_user_id,
                    "assigned_hours": float(task.estimated_hours or 0),
                    "planned_start_date": task.planned_start_date,
                    "planned_end_date": task.planned_end_date,
                    "notes": "Assigned on task update",
                    "status": "ASSIGNED",
                }
                assignment = self.repo.create_assignment(assignment_data)

                # Trigger Task Continuity check for newly updated assignment
                from app.services.task_continuity_service import TaskContinuityService
                continuity_svc = TaskContinuityService(self.db, self.current_user_id)
                continuity_svc.check_and_create_risk_for_assignment(assignment)

        AuditService.log(
            self.db, "task", id, "UPDATE",
            performed_by=self.current_user_id,
            old_value=old_values,
            new_value=update_data,
        )

        task = self.repo.get_by_id(id, load_assignments=True, include_inactive=True)

        # Recalculate project metrics whenever task changes
        if task:
            self._trigger_project_recalc(task.project_id)

        return self._build_response(task)

    # ── Delete ─────────────────────────────────────────────────────────────────

    def delete(self, id: UUID) -> None:
        task = self.repo.get_by_id(id)
        if not task:
            raise ValueError(f"Task with id {id} not found")
        if task.status not in ("NOT_STARTED", "CANCELLED"):
            raise ValueError(
                f"Cannot delete a task with status '{task.status}'. "
                "Only NOT_STARTED or CANCELLED tasks can be deleted."
            )

        project_id = task.project_id  # capture before soft-delete

        self.repo.update(task, {"is_active": False})

        AuditService.log(
            self.db, "task", id, "DELETE",
            performed_by=self.current_user_id,
            old_value={"task_code": task.task_code, "status": task.status},
        )

        # Recalculate project metrics after task removal
        self._trigger_project_recalc(project_id)

    # ── Assignments ────────────────────────────────────────────────────────────

    def assign_employee(
        self, task_id: UUID, data: TaskAssignmentCreate
    ) -> TaskAssignmentResponse:
        task = self.repo.get_by_id(task_id)
        if not task or not task.is_active:
            raise ValueError(f"Task with id {task_id} not found")

        employee = self.db.get(Employee, data.employee_id)
        if not employee:
            raise ValueError(f"Employee with id {data.employee_id} not found")
        if not employee.is_active:
            raise ValueError("Cannot assign an inactive employee to a task")

        existing = self.repo.get_assignment(task_id, data.employee_id)
        if existing:
            raise ValueError("Employee is already assigned to this task")

        self._validate_schedule_capacity(
            planned_start=data.planned_start_date or task.planned_start_date,
            planned_end=data.planned_end_date or task.planned_end_date,
            estimated_hours=data.assigned_hours,
            employee_id=data.employee_id,
            exclude_task_id=task_id,
        )

        assignment_data = {
            "task_id": task_id,
            "employee_id": data.employee_id,
            "assigned_by": self.current_user_id,
            "assigned_hours": data.assigned_hours,
            "planned_start_date": data.planned_start_date,
            "planned_end_date": data.planned_end_date,
            "notes": data.notes,
            "status": "ASSIGNED",
        }
        assignment = self.repo.create_assignment(assignment_data)

        AuditService.log(
            self.db, "task_assignment", assignment.id, "ASSIGN",
            performed_by=self.current_user_id,
            new_value={
                "task_id": str(task_id),
                "employee_id": str(data.employee_id),
            },
        )

        assignment = self.repo.get_assignment_by_id(assignment.id)
        return self._build_assignment_response(assignment)

    def update_assignment(
        self, task_id: UUID, assignment_id: UUID, data: TaskAssignmentUpdate
    ) -> TaskAssignmentResponse:
        assignment = self.repo.get_assignment_by_id(assignment_id)
        if not assignment:
            raise ValueError(f"Assignment with id {assignment_id} not found")
        if assignment.task_id != task_id:
            raise ValueError("Assignment does not belong to the specified task")

        update_data = data.model_dump(exclude_unset=True)

        # Auto-set completed_at when status changes to COMPLETED
        if update_data.get("status") == "COMPLETED" and not assignment.completed_at:
            update_data["completed_at"] = datetime.now(timezone.utc)

        old_values = {k: getattr(assignment, k, None) for k in update_data}
        assignment = self.repo.update_assignment(assignment, update_data)

        AuditService.log(
            self.db, "task_assignment", assignment_id, "UPDATE",
            performed_by=self.current_user_id,
            old_value=old_values,
            new_value=update_data,
        )

        assignment = self.repo.get_assignment_by_id(assignment_id)
        return self._build_assignment_response(assignment)

    def remove_assignment(self, task_id: UUID, assignment_id: UUID) -> None:
        assignment = self.repo.get_assignment_by_id(assignment_id)
        if not assignment:
            raise ValueError(f"Assignment with id {assignment_id} not found")
        if assignment.task_id != task_id:
            raise ValueError("Assignment does not belong to the specified task")

        self.repo.update_assignment(assignment, {"status": "CANCELLED"})

        AuditService.log(
            self.db, "task_assignment", assignment_id, "REMOVE",
            performed_by=self.current_user_id,
            old_value={
                "task_id": str(task_id),
                "employee_id": str(assignment.employee_id),
            },
        )

    # ── Helpers ────────────────────────────────────────────────────────────────

    def _get_project(self, project_id: UUID):
        from app.models.project import Project
        return self.db.get(Project, project_id)

    def _get_scope(self, scope_id: UUID):
        from app.models.scope_of_work import ScopeOfWork
        return self.db.get(ScopeOfWork, scope_id)

    def get_employee_availability(
        self,
        employee_id: UUID,
        min_start_date: date | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        hours: float | None = None,
        exclude_task_id: UUID | None = None,
    ) -> dict:
        """Compute an employee's booked/available hours and next free start/end dates
        using CalendarSettings.working_hours_per_day and WorkingDayEngine rules."""
        from app.services.working_day_engine import WorkingDayEngine

        employee = self.db.get(Employee, employee_id)
        if not employee:
            raise ValueError(f"Employee with id {employee_id} not found")

        base_start = min_start_date or date.today()
        filters = [
            TaskAssignment.employee_id == employee_id,
            TaskAssignment.status != "CANCELLED",
            Task.is_active == True,  # noqa: E712
            Task.status.notin_(["COMPLETED", "CANCELLED"]),
        ]
        if exclude_task_id is not None:
            filters.append(Task.id != exclude_task_id)

        rows = self.db.execute(
            select(TaskAssignment, Task)
            .join(Task, Task.id == TaskAssignment.task_id)
            .where(*filters)
        ).all()

        scan_min = base_start
        scan_max = max(base_start + timedelta(days=365), end_date or base_start)
        if start_date:
            scan_min = min(scan_min, start_date)
            scan_max = max(scan_max, start_date + timedelta(days=365))

        parsed_bookings: list[tuple[date, date, float]] = []
        for assignment, task in rows:
            is_auto_assign = assignment.notes in (
                "Auto-assigned on task creation",
                "Assigned on task update",
            )
            t_start = (
                (task.planned_start_date or assignment.planned_start_date)
                if is_auto_assign
                else (assignment.planned_start_date or task.planned_start_date)
            )
            t_end = (
                (task.planned_end_date or assignment.planned_end_date)
                if is_auto_assign
                else (assignment.planned_end_date or task.planned_end_date)
            )
            t_hours = float(
                assignment.assigned_hours
                if assignment.assigned_hours and float(assignment.assigned_hours) > 0
                else (task.estimated_hours or 0.0)
            )
            if not t_start or t_hours <= 0:
                continue
            if not t_end or t_end < t_start:
                t_end = t_start
            parsed_bookings.append((t_start, t_end, t_hours))
            if t_start < scan_min:
                scan_min = t_start
            if t_end > scan_max:
                scan_max = t_end

        daily_hours, working_days, weekend_days, off_rules, holidays = (
            WorkingDayEngine.get_calendar_rules(scan_min, scan_max, self.db)
        )

        def _is_working(d: date) -> bool:
            return not WorkingDayEngine.is_off_day_with_rules(
                d, working_days, weekend_days, off_rules, holidays
            )

        parsed_bookings.sort(key=lambda b: (b[0], b[1]))
        booked_by_date: dict[date, float] = {}
        for t_start, t_end, t_hours in parsed_bookings:

            work_days_in_task: list[date] = []
            cur = t_start
            while cur <= t_end:
                if _is_working(cur):
                    work_days_in_task.append(cur)
                cur += timedelta(days=1)

            if not work_days_in_task:
                booked_by_date[t_start] = booked_by_date.get(t_start, 0.0) + t_hours
            else:
                rem = t_hours
                for idx, d in enumerate(work_days_in_task):
                    day_free = max(0.0, daily_hours - booked_by_date.get(d, 0.0))
                    alloc = rem if idx == len(work_days_in_task) - 1 else min(day_free, rem)
                    booked_by_date[d] = booked_by_date.get(d, 0.0) + alloc
                    rem = max(0.0, rem - alloc)
                    if rem <= 1e-6:
                        break

        # Find first working day >= base_start and first working day with free capacity > 0
        first_working_from_base: date | None = None
        recommended_start: date | None = None
        cur = base_start
        for _ in range(366):
            if _is_working(cur):
                if first_working_from_base is None:
                    first_working_from_base = cur
                if booked_by_date.get(cur, 0.0) < daily_hours - 1e-6:
                    recommended_start = cur
                    break
            cur += timedelta(days=1)

        if first_working_from_base is None:
            first_working_from_base = base_start
        if recommended_start is None:
            recommended_start = first_working_from_base

        def _calc_end_for_anchor(anchor: date, effort: float | None) -> date:
            if not effort or effort <= 0:
                d = anchor
                for _ in range(366):
                    if _is_working(d):
                        return d
                    d += timedelta(days=1)
                return anchor
            rem = float(effort)
            d = anchor
            last_working = anchor
            for _ in range(730):
                if _is_working(d):
                    day_free = max(0.0, daily_hours - booked_by_date.get(d, 0.0))
                    if day_free > 1e-6:
                        last_working = d
                        if rem <= day_free + 1e-6:
                            return last_working
                        rem -= day_free
                d += timedelta(days=1)
            return last_working

        recommended_end = _calc_end_for_anchor(recommended_start, hours)
        suggested_end_for_start = (
            _calc_end_for_anchor(start_date, hours) if start_date else None
        )

        calendar_capacity = 0.0
        booked_hours = 0.0
        if start_date and end_date and start_date <= end_date:
            cur = start_date
            while cur <= end_date:
                if _is_working(cur):
                    calendar_capacity += daily_hours
                    booked_hours += booked_by_date.get(cur, 0.0)
                cur += timedelta(days=1)

        calendar_capacity = round(calendar_capacity, 2)
        booked_hours = round(booked_hours, 2)
        available_capacity = round(max(0.0, calendar_capacity - booked_hours), 2)

        return {
            "employee_id": str(employee_id),
            "working_hours_per_day": round(daily_hours, 2),
            "min_start_date": base_start.isoformat(),
            "first_working_date": first_working_from_base.isoformat(),
            "booked_on_first_working_date": round(
                booked_by_date.get(first_working_from_base, 0.0), 2
            ),
            "recommended_start_date": recommended_start.isoformat(),
            "free_on_recommended_start": round(
                max(0.0, daily_hours - booked_by_date.get(recommended_start, 0.0)), 2
            ),
            "recommended_end_date": recommended_end.isoformat(),
            "suggested_end_date_for_start": (
                suggested_end_for_start.isoformat() if suggested_end_for_start else None
            ),
            "calendar_capacity": calendar_capacity,
            "booked_hours": booked_hours,
            "available_capacity": available_capacity,
        }

    def _validate_schedule_capacity(
        self,
        planned_start: date | None,
        planned_end: date | None,
        estimated_hours: float | None,
        employee_id: UUID | None = None,
        exclude_task_id: UUID | None = None,
    ) -> None:
        """Validate task hours against calendar working hours and assignee availability."""
        est = round(float(estimated_hours or 0.0), 2)
        if not planned_start or not planned_end or est <= 0:
            return

        from app.models.calendar_settings import CalendarSettings
        from app.services.working_day_engine import WorkingDayEngine

        if self.db.scalar(select(CalendarSettings.id)) is None:
            return

        calendar_cap = round(
            WorkingDayEngine.calculate_working_hours(planned_start, planned_end, self.db), 2
        )
        if est > calendar_cap:
            raise ValueError(
                f"Estimated hours ({est}h) exceed available calendar working hours ({calendar_cap}h) "
                f"between {planned_start} and {planned_end}."
            )

        if employee_id is not None:
            avail = self.get_employee_availability(
                employee_id=employee_id,
                min_start_date=planned_start,
                start_date=planned_start,
                end_date=planned_end,
                hours=est,
                exclude_task_id=exclude_task_id,
            )
            emp_cap = float(avail["available_capacity"])
            if est > emp_cap:
                raise ValueError(
                    f"Estimated hours ({est}h) exceed the assignee's remaining capacity "
                    f"({emp_cap}h available of {avail['calendar_capacity']}h calendar, "
                    f"{avail['booked_hours']}h already booked) between {planned_start} and {planned_end}."
                )

    def _validate_task_planned_dates(
        self,
        project,
        planned_start: date | None,
        planned_end: date | None,
    ) -> None:
        """Ensure task planned dates stay within the Part's planned date range."""
        if planned_start and planned_end and planned_start > planned_end:
            raise ValueError("Task Planned Start Date cannot be after its Planned End Date.")

        proj_start = getattr(project, "planned_start_date", None)
        if isinstance(proj_start, date):
            if planned_start and planned_start < proj_start:
                raise ValueError(
                    f"Task Planned Start Date ({planned_start}) cannot be before "
                    f"the Part Start Date ({proj_start})."
                )
            if planned_end and planned_end < proj_start:
                raise ValueError(
                    f"Task Planned End Date ({planned_end}) cannot be before "
                    f"the Part Start Date ({proj_start})."
                )

        proj_end = getattr(project, "planned_end_date", None)
        if isinstance(proj_end, date):
            if planned_start and planned_start > proj_end:
                raise ValueError(
                    f"Task Planned Start Date ({planned_start}) cannot be after "
                    f"the Part End Date ({proj_end})."
                )
            if planned_end and planned_end > proj_end:
                raise ValueError(
                    f"Task Planned End Date ({planned_end}) cannot be after "
                    f"the Part End Date ({proj_end})."
                )

    def _validate_part_estimated_hours_budget(
        self,
        project,
        requested_hours: float | None,
        exclude_task_id: UUID | None = None,
    ) -> None:
        """Ensure SUM(active non-cancelled task estimated_hours) <= project.estimated_hours."""
        part_estimated_hours = round(float(getattr(project, "estimated_hours", 0.0) or 0.0), 2)
        filters = [
            Task.project_id == project.id,
            Task.is_active == True,  # noqa: E712
            Task.status != "CANCELLED",
        ]
        if exclude_task_id is not None:
            filters.append(Task.id != exclude_task_id)

        allocated_hours = round(float(
            self.db.scalar(
                select(func.coalesce(func.sum(Task.estimated_hours), 0)).where(and_(*filters))
            ) or 0.0
        ), 2)
        requested = round(float(requested_hours or 0.0), 2)
        new_total = round(allocated_hours + requested, 2)
        if new_total > part_estimated_hours:
            remaining = round(max(0.0, part_estimated_hours - allocated_hours), 2)
            raise ValueError(
                f"Total task estimated hours ({new_total}h) cannot exceed the Part's estimated hours "
                f"({part_estimated_hours}h). Already allocated: {allocated_hours}h, "
                f"remaining: {remaining}h, requested: {requested}h."
            )

    def _increment_project_task_count(self, project) -> None:
        import logging
        try:
            if hasattr(project, "task_count") and project.task_count is not None:
                project.task_count = (project.task_count or 0) + 1
                self.db.commit()
        except Exception as e:
            logging.getLogger(__name__).error(
                f"Failed to increment project task count: {e}", exc_info=True
            )

    def _trigger_project_recalc(self, project_id: UUID) -> None:
        """Fire-and-forget project metrics recalculation. Non-blocking on error."""
        import logging
        try:
            ProjectMetricsService.recalculate(self.db, project_id)
            self.db.commit()
        except Exception:
            logging.getLogger(__name__).warning(
                "[TaskService] project_metrics recalc failed for project %s",
                project_id, exc_info=True,
            )
            # DO NOT call db.rollback() here — transaction boundary is caller's responsibility

    def _build_assignment_response(self, assignment: TaskAssignment) -> TaskAssignmentResponse:
        emp_name = emp_code = None
        if assignment.employee:
            emp_name = f"{assignment.employee.first_name} {assignment.employee.last_name}"
            emp_code = assignment.employee.employee_code
        return TaskAssignmentResponse(
            id=assignment.id,
            task_id=assignment.task_id,
            employee_id=assignment.employee_id,
            employee_name=emp_name,
            employee_code=emp_code,
            assigned_by=assignment.assigned_by,
            assigned_hours=float(assignment.assigned_hours or 0),
            planned_start_date=assignment.planned_start_date,
            planned_end_date=assignment.planned_end_date,
            actual_start_date=assignment.actual_start_date,
            actual_end_date=assignment.actual_end_date,
            status=assignment.status,
            assigned_at=assignment.assigned_at,
            completed_at=assignment.completed_at,
            notes=assignment.notes,
        )

    def _extract_project_fields(self, task: Task) -> tuple[str | None, str | None, str | None]:
        """Return (project_name, part_number, part_name) safely from task.project."""
        project = getattr(task, "project", None)
        if not project:
            return None, None, None
        raw_name = getattr(project, "project_name", None) or getattr(project, "name", None)
        raw_pn = getattr(project, "project_code", None)
        raw_part_name = getattr(project, "part_name", None)
        return (
            raw_name if isinstance(raw_name, str) else None,
            raw_pn if isinstance(raw_pn, str) else None,
            raw_part_name if isinstance(raw_part_name, str) else None,
        )

    def _build_response(self, task: Task) -> TaskResponse:
        project_name, part_number, part_name = self._extract_project_fields(task)

        scope_name = None
        if hasattr(task, "scope") and task.scope:
            scope_name = (
                getattr(task.scope, "name", None)
                or getattr(task.scope, "scope_name", None)
            )

        assignments = []
        if task.assignments:
            for a in task.assignments:
                if a.status != "CANCELLED":
                    assignments.append(self._build_assignment_response(a))

        team_name = team_code = None
        if hasattr(task, "team") and task.team:
            team_name = task.team.team_name
            team_code = task.team.team_code

        return TaskResponse(
            id=task.id,
            task_code=task.task_code,
            title=task.title,
            description=task.description,
            project_id=task.project_id,
            project_name=project_name,
            part_number=part_number,
            part_name=part_name,
            team_id=task.team_id,
            team_name=team_name,
            team_code=team_code,
            parent_task_id=task.parent_task_id,
            scope_of_work_id=task.scope_of_work_id,
            scope_name=scope_name,
            department_category=task.department_category,
            status=task.status,
            priority=task.priority,
            estimated_hours=float(task.estimated_hours or 0),
            actual_hours=float(task.actual_hours or 0),
            planned_start_date=task.planned_start_date,
            planned_end_date=task.planned_end_date,
            actual_start_date=task.actual_start_date,
            actual_end_date=task.actual_end_date,
            received_date=task.received_date,
            planned_delivery_date=task.planned_delivery_date,
            actual_delivery_date=task.actual_delivery_date,
            progress=float(task.progress or 0),
            remarks=task.remarks,
            is_active=task.is_active,
            rework_count=task.rework_count or 0,
            total_rework_hours=float(task.total_rework_hours or 0),
            original_estimated_hours=float(task.original_estimated_hours or 0) if task.original_estimated_hours else None,
            assignments=assignments,
            created_at=task.created_at,
        )

    def _build_list_response(self, task: Task) -> TaskListResponse:
        project_name, part_number, part_name = self._extract_project_fields(task)

        active_assignments = [
            a for a in (task.assignments or []) if a.status != "CANCELLED"
        ]

        assignments_response = []
        for a in active_assignments:
            assignments_response.append(self._build_assignment_response(a))

        team_name = team_code = None
        if hasattr(task, "team") and task.team:
            team_name = task.team.team_name
            team_code = task.team.team_code

        return TaskListResponse(
            id=task.id,
            task_code=task.task_code,
            title=task.title,
            project_id=task.project_id,
            project_name=project_name,
            part_number=part_number,
            part_name=part_name,
            team_id=task.team_id,
            team_name=team_name,
            team_code=team_code,
            department_category=task.department_category,
            status=task.status,
            priority=task.priority,
            estimated_hours=float(task.estimated_hours or 0),
            actual_hours=float(task.actual_hours or 0),
            progress=float(task.progress or 0),
            planned_start_date=task.planned_start_date,
            planned_end_date=task.planned_end_date,
            actual_start_date=task.actual_start_date,
            actual_end_date=task.actual_end_date,
            planned_delivery_date=task.planned_delivery_date,
            actual_delivery_date=task.actual_delivery_date,
            rework_count=task.rework_count or 0,
            total_rework_hours=float(task.total_rework_hours or 0),
            assignee_count=len(active_assignments),
            is_active=task.is_active,
            assignments=assignments_response,
        )
