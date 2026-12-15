from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.orm import joinedload, selectinload

from app.models.employee import Employee
from app.models.project import Project
from app.models.project_member import ProjectMember
from app.repositories.project_repository import ProjectRepository
from app.schemas.project import ProjectCreate, ProjectResponse, ProjectUpdate
from app.services.audit_service import AuditService
from app.services.scheduling_service import SchedulingService



class ProjectService:
    def __init__(self, db, current_user_id: UUID | None = None):
        self.db = db
        self.repo = ProjectRepository(db)
        self.current_user_id = current_user_id

    # ── helpers ──────────────────────────────────────────────────────────────

    def _get_client(self, client_id: UUID):
        from app.models.client import Client
        return self.db.get(Client, client_id)

    def _to_response(self, project: Project, task_count: int = 0,
                     completed_task_count: int = 0) -> ProjectResponse:
        client_name: str | None = None
        if project.client:
            client_name = getattr(project.client, "name", None) or getattr(
                project.client, "client_name", None
            )

        pm_name: str | None = None
        if project.project_manager:
            pm = project.project_manager
            pm_name = f"{pm.first_name} {pm.last_name}"

        dept_name = dept_code = None
        if hasattr(project, "department") and project.department:
            dept_name = project.department.name
            dept_code = project.department.code

        data = {
            "id": project.id,
            "part_number": project.project_code,
            "name": project.name,
            "part_name": project.part_name,
            "description": project.description,
            "client_id": project.client_id,
            "client_name": client_name,
            "project_manager_id": project.project_manager_id,
            "project_manager_name": pm_name,
            "department_id": project.department_id,
            "department_name": dept_name,
            "department_code": dept_code,
            "status": project.status,
            "priority": project.priority,
            "is_billable": project.is_billable,
            "planned_start_date": project.planned_start_date,
            "planned_end_date": project.planned_end_date,
            "actual_start_date": project.actual_start_date,
            "actual_end_date": project.actual_end_date,
            "estimated_hours": float(project.estimated_hours or 0),
            "contract_hours": float(project.contract_hours) if project.contract_hours is not None else None,
            "invoice_status": project.invoice_status,
            "tok_form": project.tok_form,
            "feedback_status": project.feedback_status,
            "status_reason": project.status_reason,
            "is_active": project.is_active,
            "task_count": task_count,
            "completed_task_count": completed_task_count,
            # Read from stored computed columns — never compute on-the-fly
            "actual_hours": float(project.actual_hours or 0),
            "progress": float(project.progress or 0),
            "created_at": project.created_at,
        }
        return ProjectResponse(**data)

    def _get_task_counts(self, project_id: UUID) -> tuple[int, int]:
        """Returns (total_tasks, completed_tasks)."""
        import logging
        try:
            from app.models.task import Task
            total = self.db.scalar(
                select(func.count(Task.id)).where(
                    and_(Task.project_id == project_id, Task.is_active == True)  # noqa: E712
                )
            ) or 0
            completed = self.db.scalar(
                select(func.count(Task.id)).where(
                    and_(
                        Task.project_id == project_id,
                        Task.status == "COMPLETED",
                        Task.is_active == True,  # noqa: E712
                    )
                )
            ) or 0
            return total, completed
        except Exception as e:
            logging.getLogger(__name__).error(
                f"Failed to get task counts for project {project_id}: {e}", exc_info=True
            )
            return 0, 0

    # ── public API ────────────────────────────────────────────────────────────

    def get_all(
        self,
        skip: int = 0,
        limit: int = 100,
        search: str | None = None,
        client_id: UUID | None = None,
        status: str | None = None,
        user_context=None,
    ) -> tuple[list[ProjectResponse], int]:
        if user_context:
            projects = self.repo.get_all_scoped(
                user_context, skip=skip, limit=limit, search=search, client_id=client_id, status=status
            )
            total = self.repo.count_scoped(
                user_context, search=search, client_id=client_id, status=status
            )
        else:
            projects = self.repo.get_all(
                skip=skip, limit=limit, search=search, client_id=client_id, status=status
            )
            total = self.repo.count(search=search, client_id=client_id, status=status)

        responses: list[ProjectResponse] = []
        for p in projects:
            tc, cc = self._get_task_counts(p.id)
            responses.append(self._to_response(p, task_count=tc, completed_task_count=cc))
        return responses, total

    def get_by_id(self, id: UUID, user_context=None) -> ProjectResponse:
        project = self.repo.get_by_id(id)
        if not project:
            raise ValueError(f"Project with id {id} not found")
        # Enforce visibility check if user_context is provided
        if user_context and not self.repo.is_visible_to_user(id, user_context):
            raise ValueError("You do not have permission to view this project")
        tc, cc = self._get_task_counts(id)
        return self._to_response(project, task_count=tc, completed_task_count=cc)

    def create(self, data: ProjectCreate) -> ProjectResponse:
        # Validate client exists and is active
        client = self._get_client(data.client_id)
        if not client:
            raise ValueError(f"Client with id {data.client_id} not found")
        if not getattr(client, "is_active", True):
            raise ValueError(f"Client with id {data.client_id} is not active")

        # Validate department exists and is active if provided
        if data.department_id is not None:
            from app.models.department import Department
            dept = self.db.get(Department, data.department_id)
            if not dept:
                raise ValueError(f"Department with id {data.department_id} not found")
            if not getattr(dept, "is_active", True):
                raise ValueError(f"Department with id {data.department_id} is not active")

        # Validate project_code (mapped from part_number) uniqueness
        if self.repo.get_by_code(data.part_number):
            raise ValueError(f"Project with Part Number '{data.part_number}' already exists")

        # Validate project_manager_id if provided
        if data.project_manager_id is not None:
            pm = self.db.get(Employee, data.project_manager_id)
            if not pm:
                raise ValueError(f"Employee (project manager) with id {data.project_manager_id} not found")

        # Live Scheduling Logic: Auto-suggest planned_end_date only when omitted; allow custom end dates >= start date
        planned_start = data.planned_start_date
        planned_end = data.planned_end_date
        est_hours = float(data.estimated_hours or 0.0)

        if planned_start and est_hours > 0 and not planned_end:
            planned_end = SchedulingService.calculate_end_date(planned_start, est_hours, self.db)

        if planned_start and planned_end and planned_start > planned_end:
            raise ValueError("Planned start date cannot be after planned end date")

        payload = data.model_dump()
        payload["project_code"] = payload.pop("part_number")
        payload["planned_end_date"] = planned_end
        payload["created_by"] = self.current_user_id

        try:
            project = self.repo.create(payload)
            # Reload with joins
            project = self.repo.get_by_id(project.id)
            AuditService.log(
                self.db,
                "project",
                project.id,
                "CREATE",
                performed_by=self.current_user_id,
                new_value={
                    "project_code": project.project_code,
                    "name": project.name,
                    "client_id": str(project.client_id),
                    "status": project.status,
                },
            )
            return self._to_response(project)
        except Exception:
            self.db.rollback()
            raise

    def update(self, id: UUID, data: ProjectUpdate) -> ProjectResponse:
        project = self.repo.get_by_id(id)
        if not project:
            raise ValueError(f"Project with id {id} not found")

        update_data = data.model_dump(exclude_unset=True)

        if "part_number" in update_data:
            update_data["project_code"] = update_data.pop("part_number")

        # Validate project_code uniqueness (excluding self)
        if "project_code" in update_data and update_data["project_code"] != project.project_code:
            existing = self.repo.get_by_code(update_data["project_code"])
            if existing and existing.id != id:
                raise ValueError(
                    f"Project with Part Number '{update_data['project_code']}' already exists"
                )

        task_count, cc = self._get_task_counts(id)

        # Validate department if changed
        if "department_id" in update_data and update_data["department_id"] != project.department_id:
            if update_data["department_id"] is not None:
                from app.models.department import Department
                dept = self.db.get(Department, update_data["department_id"])
                if not dept:
                    raise ValueError(f"Department with id {update_data['department_id']} not found")
                if not getattr(dept, "is_active", True):
                    raise ValueError(f"Department with id {update_data['department_id']} is not active")
                
                if task_count > 0:
                    raise ValueError("Cannot change the department of a project that has tasks created under it.")

        # Validate estimated_hours against already-allocated active task hours
        if "estimated_hours" in update_data:
            if update_data["estimated_hours"] is None:
                update_data.pop("estimated_hours")
            else:
                from app.models.task import Task
                allocated_hours = round(float(
                    self.db.scalar(
                        select(func.coalesce(func.sum(Task.estimated_hours), 0)).where(
                            and_(
                                Task.project_id == id,
                                Task.is_active == True,  # noqa: E712
                                Task.status != "CANCELLED",
                            )
                        )
                    ) or 0.0
                ), 2)
                requested_hours = round(float(update_data["estimated_hours"]), 2)
                if requested_hours < allocated_hours:
                    raise ValueError(
                        f"Part estimated hours ({requested_hours}h) cannot be less than "
                        f"total estimated hours already allocated to active tasks ({allocated_hours}h)."
                    )

        # Validate client if changed
        if "client_id" in update_data:
            client = self._get_client(update_data["client_id"])
            if not client:
                raise ValueError(f"Client with id {update_data['client_id']} not found")
            if not getattr(client, "is_active", True):
                raise ValueError(f"Client with id {update_data['client_id']} is not active")

        # Validate project_manager if provided
        if "project_manager_id" in update_data and update_data["project_manager_id"] is not None:
            pm = self.db.get(Employee, update_data["project_manager_id"])
            if not pm:
                raise ValueError(
                    f"Employee (project manager) with id {update_data['project_manager_id']} not found"
                )

        # Live Scheduling Logic: Auto-suggest planned_end_date only when omitted; allow custom end dates >= start date
        planned_start = update_data.get("planned_start_date", project.planned_start_date)
        planned_end = update_data.get("planned_end_date", project.planned_end_date)
        est_hours = update_data.get("estimated_hours", project.estimated_hours)
        if est_hours is None:
            est_hours = 0.0
        else:
            est_hours = float(est_hours)

        if planned_start and est_hours > 0 and not planned_end:
            planned_end = SchedulingService.calculate_end_date(planned_start, est_hours, self.db)
            update_data["planned_end_date"] = planned_end

        if planned_start and planned_end and planned_start > planned_end:
            raise ValueError("Planned start date cannot be after planned end date")

        if "planned_start_date" in update_data or "planned_end_date" in update_data:
            from app.models.task import Task
            active_tasks = self.db.scalars(
                select(Task).where(and_(Task.project_id == id, Task.is_active == True))  # noqa: E712
            ).all()
            for t in active_tasks:
                if planned_start:
                    if (t.planned_start_date and t.planned_start_date < planned_start) or (
                        t.planned_end_date and t.planned_end_date < planned_start
                    ):
                        raise ValueError(
                            f"Part planned start date ({planned_start}) cannot be after existing task "
                            f"'{t.task_code}' dates ({t.planned_start_date} to {t.planned_end_date})."
                        )
                if planned_end:
                    if (t.planned_start_date and t.planned_start_date > planned_end) or (
                        t.planned_end_date and t.planned_end_date > planned_end
                    ):
                        raise ValueError(
                            f"Part planned end date ({planned_end}) cannot be before existing task "
                            f"'{t.task_code}' dates ({t.planned_start_date} to {t.planned_end_date})."
                        )

        old_values = {k: getattr(project, k, None) for k in update_data}
        old_code = project.project_code
        new_code = update_data.get("project_code")
        task_renames = (
            self._plan_task_code_renames(id, old_code, new_code)
            if new_code is not None and new_code != old_code
            else []
        )

        try:
            for key, value in update_data.items():
                setattr(project, key, value)

            if task_renames:
                self._apply_task_code_renames(task_renames)

            self.db.flush()

            AuditService.log(
                self.db,
                "project",
                id,
                "UPDATE",
                performed_by=self.current_user_id,
                old_value=old_values,
                new_value=update_data,
            )
            for task_obj, old_task_code, new_task_code in task_renames:
                AuditService.log(
                    self.db,
                    "task",
                    task_obj.id,
                    "UPDATE",
                    performed_by=self.current_user_id,
                    old_value={"task_code": old_task_code},
                    new_value={"task_code": new_task_code},
                )

            if project.parent_project_id and any(
                k in update_data for k in ("estimated_hours", "planned_start_date", "planned_end_date", "is_active")
            ):
                from app.services.parent_project_metrics_service import ParentProjectMetricsService
                ParentProjectMetricsService.recalculate(self.db, project.parent_project_id)
            self.db.commit()
            project = self.repo.get_by_id(project.id)
            return self._to_response(project, task_count=task_count, completed_task_count=cc)
        except Exception:
            self.db.rollback()
            raise

    def _plan_task_code_renames(
        self, project_id: UUID, old_code: str, new_code: str
    ) -> list[tuple]:
        """Compute validated task_code updates when a Part's project_code changes."""
        from app.models.task import Task

        tasks = list(
            self.db.scalars(select(Task).where(Task.project_id == project_id)).all()
        )
        if not tasks:
            return []

        renames: list[tuple[Task, str, str]] = []
        unchanged_codes: set[str] = set()
        old_prefix_lower = f"{old_code.lower()}-"
        old_code_lower = old_code.lower()

        for task in tasks:
            tc = task.task_code
            tc_lower = tc.lower()
            if tc == old_code or tc_lower == old_code_lower:
                target_code = new_code
            elif tc.startswith(f"{old_code}-") or tc_lower.startswith(old_prefix_lower):
                target_code = f"{new_code}{tc[len(old_code):]}"
            else:
                unchanged_codes.add(tc)
                continue

            if len(target_code) > 100:
                raise ValueError(
                    f"Cannot rename part number to '{new_code}': "
                    f"resulting task code '{target_code}' exceeds 100 characters."
                )
            renames.append((task, tc, target_code))

        seen_targets: set[str] = set()
        for _, _, target_code in renames:
            if target_code in unchanged_codes or target_code in seen_targets:
                raise ValueError(
                    f"Cannot rename part number to '{new_code}': "
                    f"task code '{target_code}' already exists in this part."
                )
            seen_targets.add(target_code)

        return renames

    def _apply_task_code_renames(self, renames: list[tuple]) -> None:
        """Apply planned task_code renames safely even if old and new code sets overlap."""
        old_codes = {old_tc for _, old_tc, _ in renames}
        has_overlap = any(new_tc in old_codes for _, _, new_tc in renames)

        if has_overlap:
            import uuid as _uuid
            for task_obj, _, _ in renames:
                task_obj.task_code = f"__tmp_{_uuid.uuid4().hex[:16]}"
            self.db.flush()

        for task_obj, _, new_tc in renames:
            task_obj.task_code = new_tc

    def delete(self, id: UUID) -> None:
        project = self.repo.get_by_id(id)
        if not project:
            raise ValueError(f"Project with id {id} not found")

        # Block delete if active tasks exist
        try:
            from app.models.task import Task
        except ImportError as e:
            raise RuntimeError(f"Cannot delete project - Task model unavailable: {e}")

        blocking_count = self.db.scalar(
            select(func.count(Task.id)).where(
                and_(
                    Task.project_id == id,
                    Task.status.in_(["IN_PROGRESS", "NOT_STARTED"]),
                    Task.is_active == True,  # noqa: E712
                )
            )
        ) or 0
        if blocking_count:
            raise ValueError(
                f"Cannot delete project '{project.name}': {blocking_count} active task(s) "
                f"in IN_PROGRESS or NOT_STARTED state. Complete or cancel them first."
            )

        try:
            AuditService.log(
                self.db,
                "project",
                id,
                "DELETE",
                performed_by=self.current_user_id,
                old_value={
                    "project_code": project.project_code,
                    "name": project.name,
                    "status": project.status,
                },
            )
            self.repo.delete_soft(project)
        except Exception:
            self.db.rollback()
            raise

    def update_status(self, id: UUID, new_status: str, reason: str | None = None) -> ProjectResponse:
        project = self.repo.get_by_id(id)
        if not project:
            raise ValueError(f"Project with id {id} not found")

        update_data: dict = {"status": new_status}
        if reason is not None:
            update_data["status_reason"] = reason

        old_status = project.status
        try:
            project = self.repo.update(project, update_data)
            project = self.repo.get_by_id(project.id)
            AuditService.log(
                self.db,
                "project",
                id,
                "STATUS_CHANGE",
                performed_by=self.current_user_id,
                old_value={"status": old_status},
                new_value={"status": new_status, "status_reason": reason},
            )
            tc, cc = self._get_task_counts(id)
            return self._to_response(project, task_count=tc, completed_task_count=cc)
        except Exception:
            self.db.rollback()
            raise

    # ── Member management ──────────────────────────────────────────────────────

    def _is_pm_or_admin(self, project, user_context) -> bool:
        from app.core.rbac import DataAccessLevel
        if user_context is None:
            return False
        if user_context.is_super_admin or user_context.data_access_level == DataAccessLevel.FULL:
            return True
        return project.project_manager_id == user_context.employee_id

    def get_members(self, project_id: UUID) -> list:
        from app.schemas.project import ProjectMemberResponse
        project = self.repo.get_by_id(project_id)
        if not project:
            raise ValueError(f"Project with id {project_id} not found")
        members = self.repo.get_members(project_id)
        results = []
        for m in members:
            emp_name = emp_code = None
            if m.employee:
                emp_name = f"{m.employee.first_name} {m.employee.last_name}"
                emp_code = m.employee.employee_code
            results.append(ProjectMemberResponse(
                id=m.id,
                project_id=m.project_id,
                employee_id=m.employee_id,
                employee_name=emp_name,
                employee_code=emp_code,
                role=m.role,
                allocation_pct=m.allocation_pct,
                joined_at=m.joined_at,
            ))
        return results

    def add_member(self, project_id: UUID, employee_id: UUID, role: str, allocation_pct: int,
                   user_context=None):
        from app.schemas.project import ProjectMemberResponse
        project = self.repo.get_by_id(project_id)
        if not project:
            raise ValueError(f"Project with id {project_id} not found")

        if not self._is_pm_or_admin(project, user_context):
            raise PermissionError("Only the project manager or an admin can add members")

        employee = self.db.get(Employee, employee_id)
        if not employee:
            raise ValueError(f"Employee with id {employee_id} not found")
        if not employee.is_active:
            raise ValueError("Cannot add an inactive employee as a project member")

        existing = self.repo.get_active_member(project_id, employee_id)
        if existing:
            raise ValueError("Employee is already an active member of this project")

        member = self.repo.add_member({
            "project_id": project_id,
            "employee_id": employee_id,
            "role": role,
            "allocation_pct": allocation_pct,
        })

        # Reload to get relationships
        member = self.repo.get_member_by_id(member.id)
        emp_name = emp_code = None
        if member.employee:
            emp_name = f"{member.employee.first_name} {member.employee.last_name}"
            emp_code = member.employee.employee_code

        AuditService.log(
            self.db, "project_member", member.id, "ADD_MEMBER",
            performed_by=self.current_user_id,
            new_value={"project_id": str(project_id), "employee_id": str(employee_id), "role": role},
        )

        try:
            self._send_assignment_email(member, project)
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"Failed to send member assignment email: {e}")

        return ProjectMemberResponse(
            id=member.id,
            project_id=member.project_id,
            employee_id=member.employee_id,
            employee_name=emp_name,
            employee_code=emp_code,
            role=member.role,
            allocation_pct=member.allocation_pct,
            joined_at=member.joined_at,
        )

    def _send_assignment_email(self, member, project) -> None:
        tl_employee = self.db.get(Employee, self.current_user_id)
        tl_email = tl_employee.email if (tl_employee and tl_employee.email) else None
        tl_name = f"{tl_employee.first_name} {tl_employee.last_name}" if tl_employee else "Team Lead"

        employee = member.employee
        if not employee or not employee.email:
            import logging
            logger = logging.getLogger(__name__)
            logger.warning("Assigned employee has no email address. Skipping email notification.")
            return

        subject = f"Assigned to Part: {project.project_code} - {project.part_name or project.name}"
        
        # Build beautiful HTML body
        html_content = f"""
        <html>
            <body style="font-family: Arial, sans-serif; color: #333333; line-height: 1.6;">
                <div style="max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e0e0e0; border-radius: 8px; background-color: #ffffff;">
                    <h2 style="color: #206bc4; margin-top: 0;">New Part Assignment</h2>
                    <p>Hello {employee.first_name} {employee.last_name},</p>
                    <p>You have been assigned to the following Part / Project in the ERP:</p>
                    <hr style="border: 0; border-top: 1px solid #eeeeee; margin: 20px 0;" />
                    <table style="width: 100%; border-collapse: collapse;">
                        <tr>
                            <td style="padding: 6px 0; font-weight: bold; width: 150px;">Part Number:</td>
                            <td style="padding: 6px 0;">{project.project_code}</td>
                        </tr>
                        <tr>
                            <td style="padding: 6px 0; font-weight: bold;">Part Name:</td>
                            <td style="padding: 6px 0;">{project.part_name or project.name}</td>
                        </tr>
                        <tr>
                            <td style="padding: 6px 0; font-weight: bold;">Assigned Role:</td>
                            <td style="padding: 6px 0;">{member.role}</td>
                        </tr>
                        <tr>
                            <td style="padding: 6px 0; font-weight: bold;">Allocation:</td>
                            <td style="padding: 6px 0;">{member.allocation_pct}%</td>
                        </tr>
                        <tr>
                            <td style="padding: 6px 0; font-weight: bold;">Assigned By:</td>
                            <td style="padding: 6px 0;">{tl_name} ({tl_email or 'N/A'})</td>
                        </tr>
                    </table>
                    <hr style="border: 0; border-top: 1px solid #eeeeee; margin: 20px 0;" />
                    <p style="font-size: 0.9em; color: #666666;">
                        Please log in to the ERP Portal to check your assigned parts, log hours, or view dashboard metrics.
                    </p>
                </div>
            </body>
        </html>
        """
        
        from app.services.email_service import EmailService
        EmailService.send_email_with_active_config(
            db=self.db,
            to_email=employee.email,
            subject=subject,
            html_content=html_content,
            cc_email=tl_email
        )

    def remove_member(self, project_id: UUID, member_id: UUID, user_context=None) -> None:
        project = self.repo.get_by_id(project_id)
        if not project:
            raise ValueError(f"Project with id {project_id} not found")

        if not self._is_pm_or_admin(project, user_context):
            raise PermissionError("Only the project manager or an admin can remove members")

        member = self.repo.get_member_by_id(member_id)
        if not member or member.project_id != project_id:
            raise ValueError(f"Member with id {member_id} not found in this project")
        if member.left_at is not None:
            raise ValueError("Member has already been removed from this project")

        self.repo.remove_member(member)

        AuditService.log(
            self.db, "project_member", member_id, "REMOVE_MEMBER",
            performed_by=self.current_user_id,
            old_value={"project_id": str(project_id), "employee_id": str(member.employee_id)},
        )

    def get_project_stats(self, id: UUID) -> dict:
        project = self.repo.get_by_id(id)
        if not project:
            raise ValueError(f"Project with id {id} not found")

        tc, cc = self._get_task_counts(id)

        member_count = 0
        try:
            from app.models.project_member import ProjectMember
            member_count = self.db.scalar(
                select(func.count(ProjectMember.id)).where(
                    and_(
                        ProjectMember.project_id == id,
                        ProjectMember.left_at.is_(None),
                    )
                )
            ) or 0
        except Exception:
            pass

        estimated = float(project.estimated_hours or 0)
        actual_hours = float(project.actual_hours or 0)
        contract = float(project.contract_hours) if project.contract_hours is not None else None
        hours_remaining = max(0.0, estimated - actual_hours) if estimated else None

        # Get team statistics for this project
        from app.models.team import Team
        from app.models.task import Task
        
        stmt = (
            select(
                Team.team_name,
                func.count(Task.id).label("task_count"),
                func.sum(Task.estimated_hours).label("planned_hours"),
                func.sum(Task.actual_hours).label("actual_hours"),
                func.sum(Task.progress * Task.estimated_hours).label("completed_hours"),
            )
            .join(Task, Task.team_id == Team.id)
            .where(and_(Task.project_id == id, Task.is_active == True))
            .group_by(Team.id, Team.team_name)
            .order_by(Team.team_name)
        )
        rows = self.db.execute(stmt).all()
        
        team_stats = []
        teams_involved = []
        for r in rows:
            planned_hours = float(r.planned_hours or 0.0)
            completed_hours = float(r.completed_hours or 0.0)
            
            # Count open tasks for this team in this project
            open_count = self.db.scalar(
                select(func.count(Task.id))
                .join(Team, Task.team_id == Team.id)
                .where(
                    and_(
                        Task.project_id == id,
                        Task.is_active == True,
                        Team.team_name == r.team_name,
                        Task.status != "COMPLETED",
                        Task.status != "CANCELLED"
                    )
                )
            ) or 0
            
            if planned_hours > 0:
                completion_pct = round((completed_hours / planned_hours) * 100.0, 1)
            else:
                completion_pct = 100.0 if open_count == 0 else 0.0
                
            remaining_hours = max(0.0, planned_hours - completed_hours)
            
            stats_dict = {
                "team_name": r.team_name,
                "task_count": r.task_count,
                "planned_hours": round(planned_hours, 1),
                "actual_hours": round(float(r.actual_hours or 0.0), 1),
                "remaining_hours": round(remaining_hours, 1),
                "completed_hours": round(completed_hours, 1),
                "completion_pct": completion_pct,
            }
            team_stats.append(stats_dict)
            teams_involved.append(r.team_name)

        # Get department statistics for this project (derived from task.department_category)
        dept_stmt = (
            select(
                Task.department_category,
                func.count(Task.id).label("task_count"),
                func.sum(Task.estimated_hours).label("planned_hours"),
                func.sum(Task.actual_hours).label("actual_hours"),
            )
            .where(and_(Task.project_id == id, Task.is_active == True, Task.department_category.isnot(None)))
            .group_by(Task.department_category)
            .order_by(Task.department_category)
        )
        dept_rows = self.db.execute(dept_stmt).all()
        
        department_stats = []
        for dr in dept_rows:
            department_stats.append({
                "department_category": dr.department_category,
                "task_count": dr.task_count,
                "planned_hours": round(float(dr.planned_hours or 0.0), 1),
                "actual_hours": round(float(dr.actual_hours or 0.0), 1),
            })

        # Get individual task details & effort breakdown for this project
        from app.models.task_assignment import TaskAssignment

        task_stmt = (
            select(Task)
            .options(
                joinedload(Task.team),
                selectinload(Task.assignments).joinedload(TaskAssignment.employee),
            )
            .where(and_(Task.project_id == id, Task.is_active == True))  # noqa: E712
            .order_by(Task.task_code, Task.created_at)
        )
        project_tasks = self.db.scalars(task_stmt).unique().all()

        task_stats = []
        for t in project_tasks:
            t_planned = float(t.estimated_hours or 0.0)
            t_actual = float(t.actual_hours or 0.0)
            t_progress = float(t.progress or 0.0)
            t_completed = t_progress * t_planned
            t_remaining = max(0.0, t_planned - t_completed)

            if t_planned > 0:
                t_completion_pct = round((t_completed / t_planned) * 100.0, 1)
            elif t_progress > 0:
                t_completion_pct = round(t_progress * 100.0, 1)
            else:
                t_completion_pct = 100.0 if t.status in ("COMPLETED", "CANCELLED") else 0.0

            assignees = []
            for a in (t.assignments or []):
                if a.status != "CANCELLED" and a.employee:
                    full_name = f"{a.employee.first_name} {a.employee.last_name}".strip()
                    assignees.append(full_name or a.employee.employee_code)

            task_stats.append({
                "id": str(t.id),
                "task_code": t.task_code,
                "title": t.title,
                "team_name": t.team.team_name if t.team else None,
                "department_category": t.department_category,
                "status": t.status,
                "priority": t.priority,
                "assignees": assignees,
                "planned_start_date": t.planned_start_date.isoformat() if t.planned_start_date else None,
                "planned_end_date": t.planned_end_date.isoformat() if t.planned_end_date else None,
                "actual_start_date": t.actual_start_date.isoformat() if t.actual_start_date else None,
                "actual_end_date": t.actual_end_date.isoformat() if t.actual_end_date else None,
                "planned_hours": round(t_planned, 2),
                "actual_hours": round(t_actual, 2),
                "completed_hours": round(t_completed, 2),
                "remaining_hours": round(t_remaining, 2),
                "completion_pct": t_completion_pct,
            })

        return {
            "project_id": str(id),
            "project_code": project.project_code,
            "part_number": project.project_code,
            "name": project.name,
            "status": project.status,
            "task_count": tc,
            "completed_task_count": cc,
            "pending_task_count": tc - cc,
            "completion_pct": round(float(project.progress or 0), 1),
            "member_count": member_count,
            "estimated_hours": estimated,
            "contract_hours": contract,
            "actual_hours": actual_hours,
            "hours_remaining": hours_remaining,
            "teams_involved": teams_involved,
            "total_teams_involved": len(teams_involved),
            "team_stats": team_stats,
            "department_stats": department_stats,
            "task_stats": task_stats,
        }

    def recalculate_all(self) -> dict:
        """Admin backfill: recalculate metrics for every active project."""
        import logging
        from app.services.project_metrics_service import ProjectMetricsService

        projects = self.db.scalars(
            select(Project).where(Project.is_active == True)  # noqa: E712
        ).all()

        results: dict = {"total": len(projects), "updated": 0, "errors": []}
        for project in projects:
            try:
                ProjectMetricsService.recalculate(self.db, project.id)
                self.db.commit()
                results["updated"] += 1
            except Exception as exc:
                # Roll back the poisoned transaction first so this one failure
                # doesn't cascade and fail every remaining project in the loop.
                self.db.rollback()
                logging.getLogger(__name__).warning(
                    "[ProjectService] recalculate_all failed for project %s: %s",
                    project.id, exc,
                )
                results["errors"].append({"project_id": str(project.id), "error": str(exc)})
        return results
