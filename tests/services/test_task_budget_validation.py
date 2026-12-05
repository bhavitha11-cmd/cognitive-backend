"""
Tests verifying Part estimated_hours preservation, task budget & date bounds,
and employee remaining daily capacity & update sync.
"""
from __future__ import annotations

import uuid
from datetime import date
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

from app.database.base import Base
from app.models.calendar_settings import CalendarSettings
from app.models.client import Client
from app.models.department import Department
from app.models.employee import Employee
from app.models.project import Project
from app.models.team import Team
from app.schemas.project import ProjectCreate, ProjectUpdate
from app.schemas.task import TaskCreate, TaskUpdate
from app.services.project_service import ProjectService
from app.services.task_service import TaskService


@compiles(JSONB, "sqlite")
def compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


@pytest.fixture(name="db_session")
def fixture_db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def _seed_part_and_team(
    db_session: Session,
    part_hours: float = 80.0,
    planned_start_date: date | None = None,
    planned_end_date: date | None = None,
    working_hours_per_day: float = 8.0,
):
    dept = Department(
        id=uuid.uuid4(),
        name="CAD Dept",
        code=f"CAD-{uuid.uuid4().hex[:4]}",
        is_active=True,
    )
    db_session.add(dept)
    db_session.flush()

    emp = Employee(
        id=uuid.uuid4(),
        employee_code=f"EMP-{uuid.uuid4().hex[:6]}",
        first_name="Test",
        last_name="User",
        email=f"test-{uuid.uuid4().hex[:6]}@company.com",
        username=f"user-{uuid.uuid4().hex[:6]}",
        password_hash="hash",
        department_id=dept.id,
        is_active=True,
    )
    client = Client(
        id=uuid.uuid4(),
        name="Budget Test Client",
        client_code=f"BTC-{uuid.uuid4().hex[:6]}",
        is_active=True,
    )
    team = Team(
        id=uuid.uuid4(),
        team_code=f"TM-{uuid.uuid4().hex[:4]}",
        team_name="CAD Team",
        department_id=dept.id,
        is_active=True,
    )
    db_session.add_all([emp, client, team, CalendarSettings(working_hours_per_day=working_hours_per_day)])
    db_session.flush()

    proj_svc = ProjectService(db_session, current_user_id=emp.id)
    part = proj_svc.create(
        ProjectCreate(
            part_number=f"PRT-{uuid.uuid4().hex[:6]}",
            name="Test Package",
            part_name="Test Part",
            client_id=client.id,
            department_id=dept.id,
            status="Yet To Start",
            priority="MEDIUM",
            estimated_hours=part_hours,
            planned_start_date=planned_start_date,
            planned_end_date=planned_end_date,
        )
    )
    return emp, part, team, proj_svc


def test_task_exceeding_part_estimated_hours_is_rejected(db_session: Session):
    emp, part, team, _ = _seed_part_and_team(db_session, part_hours=80.0)
    task_svc = TaskService(db_session, current_user_id=emp.id)

    with pytest.raises(ValueError, match="cannot exceed the Part's estimated hours"):
        task_svc.create(
            TaskCreate(
                project_id=part.id,
                task_code=f"{part.part_number}-001",
                title="Oversized Task",
                team_id=team.id,
                estimated_hours=90.0,
            )
        )

    db_part = db_session.get(Project, part.id)
    assert float(db_part.estimated_hours) == 80.0


def test_cumulative_tasks_cannot_exceed_part_hours_and_part_hours_unchanged(
    db_session: Session,
):
    emp, part, team, _ = _seed_part_and_team(db_session, part_hours=80.0)
    task_svc = TaskService(db_session, current_user_id=emp.id)

    t1 = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-001",
            title="First Task",
            team_id=team.id,
            estimated_hours=50.0,
        )
    )
    assert t1.estimated_hours == 50.0

    db_part = db_session.get(Project, part.id)
    assert float(db_part.estimated_hours) == 80.0

    with pytest.raises(ValueError, match="cannot exceed the Part's estimated hours"):
        task_svc.create(
            TaskCreate(
                project_id=part.id,
                task_code=f"{part.part_number}-002",
                title="Second Task Too Large",
                team_id=team.id,
                estimated_hours=40.0,
            )
        )

    t2 = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-002",
            title="Second Task Fits",
            team_id=team.id,
            estimated_hours=30.0,
        )
    )
    assert t2.estimated_hours == 30.0
    db_session.refresh(db_part)
    assert float(db_part.estimated_hours) == 80.0

    with pytest.raises(ValueError, match="cannot exceed the Part's estimated hours"):
        task_svc.update(t2.id, TaskUpdate(estimated_hours=35.0))


def test_part_estimated_hours_editable_above_allocated_tasks(db_session: Session):
    emp, part, team, proj_svc = _seed_part_and_team(db_session, part_hours=80.0)
    task_svc = TaskService(db_session, current_user_id=emp.id)

    task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-001",
            title="Allocated Task",
            team_id=team.id,
            estimated_hours=50.0,
        )
    )

    with pytest.raises(ValueError, match="cannot be less than"):
        proj_svc.update(part.id, ProjectUpdate(estimated_hours=40.0))

    updated = proj_svc.update(part.id, ProjectUpdate(estimated_hours=100.0))
    assert updated.estimated_hours == 100.0


def test_task_dates_must_stay_within_part_date_range(db_session: Session):
    part_start = date(2026, 12, 7)
    part_end = date(2026, 12, 18)
    emp, part, team, _ = _seed_part_and_team(
        db_session,
        part_hours=40.0,
        planned_start_date=part_start,
        planned_end_date=part_end,
    )
    task_svc = TaskService(db_session, current_user_id=emp.id)

    with pytest.raises(ValueError, match="cannot be before the Part Start Date"):
        task_svc.create(
            TaskCreate(
                project_id=part.id,
                task_code=f"{part.part_number}-001",
                title="Too Early Task",
                team_id=team.id,
                estimated_hours=8.0,
                planned_start_date=date(2026, 12, 6),
                planned_end_date=date(2026, 12, 10),
            )
        )

    with pytest.raises(ValueError, match="cannot be after the Part End Date"):
        task_svc.create(
            TaskCreate(
                project_id=part.id,
                task_code=f"{part.part_number}-001",
                title="Too Late Task",
                team_id=team.id,
                estimated_hours=8.0,
                planned_start_date=date(2026, 12, 10),
                planned_end_date=date(2026, 12, 19),
            )
        )

    t1 = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-001",
            title="In Range Task",
            team_id=team.id,
            estimated_hours=8.0,
            planned_start_date=date(2026, 12, 9),
            planned_end_date=date(2026, 12, 11),
        )
    )
    assert t1.planned_start_date == date(2026, 12, 9)
    assert t1.planned_end_date == date(2026, 12, 11)

    db_part = db_session.get(Project, part.id)
    assert db_part.planned_start_date == part_start
    assert db_part.planned_end_date == part_end

    with pytest.raises(ValueError, match="cannot be before the Part Start Date"):
        task_svc.update(t1.id, TaskUpdate(planned_start_date=date(2026, 12, 5)))


def test_employee_availability_respects_remaining_hours_and_calendar_settings(
    db_session: Session,
):
    part_start = date(2026, 12, 9)
    part_end = date(2026, 12, 10)
    emp, part, team, _ = _seed_part_and_team(
        db_session,
        part_hours=12.0,
        planned_start_date=part_start,
        planned_end_date=part_end,
        working_hours_per_day=6.0,
    )
    task_svc = TaskService(db_session, current_user_id=emp.id)

    task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-001",
            title="Morning Task",
            team_id=team.id,
            estimated_hours=3.0,
            planned_start_date=date(2026, 12, 9),
            planned_end_date=date(2026, 12, 9),
            assigned_employee_id=emp.id,
        )
    )

    avail = task_svc.get_employee_availability(
        employee_id=emp.id,
        min_start_date=part_start,
        start_date=date(2026, 12, 9),
        end_date=date(2026, 12, 9),
        hours=3.0,
    )
    assert avail["working_hours_per_day"] == 6.0
    assert avail["calendar_capacity"] == 6.0
    assert avail["booked_hours"] == 3.0
    assert avail["available_capacity"] == 3.0
    assert avail["recommended_start_date"] == "2026-12-09"
    assert avail["recommended_end_date"] == "2026-12-09"

    with pytest.raises(ValueError, match="remaining capacity"):
        task_svc.create(
            TaskCreate(
                project_id=part.id,
                task_code=f"{part.part_number}-002",
                title="Too Heavy For Dec 9",
                team_id=team.id,
                estimated_hours=4.0,
                planned_start_date=date(2026, 12, 9),
                planned_end_date=date(2026, 12, 9),
                assigned_employee_id=emp.id,
            )
        )

    task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-002",
            title="Afternoon Task",
            team_id=team.id,
            estimated_hours=3.0,
            planned_start_date=date(2026, 12, 9),
            planned_end_date=date(2026, 12, 9),
            assigned_employee_id=emp.id,
        )
    )

    avail_after = task_svc.get_employee_availability(
        employee_id=emp.id,
        min_start_date=part_start,
        hours=3.0,
    )
    assert avail_after["booked_on_first_working_date"] == 6.0
    assert avail_after["recommended_start_date"] == "2026-12-10"
    assert avail_after["recommended_end_date"] == "2026-12-10"


def test_editing_tasks_with_unchanged_assignee_syncs_dates_and_blocks_overbooking(
    db_session: Session,
):
    emp, part, team, _ = _seed_part_and_team(
        db_session,
        part_hours=40.0,
        planned_start_date=date(2026, 12, 7),
        planned_end_date=date(2026, 12, 12),
        working_hours_per_day=8.0,
    )
    task_svc = TaskService(db_session, current_user_id=emp.id)

    t1 = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-002",
            title="Concept Design",
            team_id=team.id,
            estimated_hours=6.0,
            planned_start_date=date(2026, 12, 7),
            planned_end_date=date(2026, 12, 9),
            assigned_employee_id=emp.id,
        )
    )
    t2 = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-003",
            title="BOM Preparation",
            team_id=team.id,
            estimated_hours=6.0,
            planned_start_date=date(2026, 12, 7),
            planned_end_date=date(2026, 12, 9),
            assigned_employee_id=emp.id,
        )
    )

    updated_t2 = task_svc.update(
        t2.id,
        TaskUpdate(
            planned_start_date=date(2026, 12, 9),
            planned_end_date=date(2026, 12, 9),
            assigned_employee_id=emp.id,
        ),
    )
    assert updated_t2.assignments[0].planned_start_date == date(2026, 12, 9)

    with pytest.raises(ValueError, match="remaining capacity"):
        task_svc.update(
            t1.id,
            TaskUpdate(
                planned_start_date=date(2026, 12, 9),
                planned_end_date=date(2026, 12, 9),
                assigned_employee_id=emp.id,
            ),
        )


def test_task1_3h_and_task2_7h_blocked_same_day_allowed_across_two_days(
    db_session: Session,
):
    emp, part, team, _ = _seed_part_and_team(
        db_session,
        part_hours=20.0,
        planned_start_date=date(2026, 12, 9),
        planned_end_date=date(2026, 12, 11),
        working_hours_per_day=8.0,
    )
    task_svc = TaskService(db_session, current_user_id=emp.id)

    # Task 1: 3h on Dec 9
    task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-001",
            title="Task 1",
            team_id=team.id,
            estimated_hours=3.0,
            planned_start_date=date(2026, 12, 9),
            planned_end_date=date(2026, 12, 9),
            assigned_employee_id=emp.id,
        )
    )

    # Task 2: 7h on the SAME single day Dec 9 -> Dec 9 (3 + 7 = 10h > 8h/day) -> MUST FAIL
    with pytest.raises(ValueError, match="remaining capacity"):
        task_svc.create(
            TaskCreate(
                project_id=part.id,
                task_code=f"{part.part_number}-002",
                title="Task 2 Same Day",
                team_id=team.id,
                estimated_hours=7.0,
                planned_start_date=date(2026, 12, 9),
                planned_end_date=date(2026, 12, 9),
                assigned_employee_id=emp.id,
            )
        )

    # Task 2: 7h spanning Dec 9 -> Dec 10 (5h on Dec 9 + 2h on Dec 10) -> SUCCEEDS
    task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-002",
            title="Task 2 Two Days",
            team_id=team.id,
            estimated_hours=7.0,
            planned_start_date=date(2026, 12, 9),
            planned_end_date=date(2026, 12, 10),
            assigned_employee_id=emp.id,
        )
    )

    # Dec 9 is now 8/8h full and Dec 10 has 2h booked -> Dec 9 has 0h free, Dec 10 has 6h free
    avail_dec9 = task_svc.get_employee_availability(
        employee_id=emp.id,
        min_start_date=date(2026, 12, 9),
        start_date=date(2026, 12, 9),
        end_date=date(2026, 12, 9),
    )
    assert avail_dec9["booked_hours"] == 8.0
    assert avail_dec9["available_capacity"] == 0.0

    avail_dec10 = task_svc.get_employee_availability(
        employee_id=emp.id,
        min_start_date=date(2026, 12, 9),
        start_date=date(2026, 12, 10),
        end_date=date(2026, 12, 10),
    )
    assert avail_dec10["booked_hours"] == 2.0
    assert avail_dec10["available_capacity"] == 6.0


def test_part_allows_custom_earlier_end_date_with_parallel_hours_and_protects_tasks(
    db_session: Session,
):
    # 18h Part starting Dec 7 can use custom Dec 7 or Dec 8 end date (parallel tasks across assignees)
    emp, part, team, proj_svc = _seed_part_and_team(
        db_session,
        part_hours=18.0,
        planned_start_date=date(2026, 12, 7),
        planned_end_date=date(2026, 12, 7),
        working_hours_per_day=8.0,
    )
    assert part.planned_start_date == date(2026, 12, 7)
    assert part.planned_end_date == date(2026, 12, 7)

    # Can also move Part end date to Dec 10 and then back to Dec 8 while no tasks conflict
    moved_out = proj_svc.update(part.id, ProjectUpdate(planned_end_date=date(2026, 12, 10)))
    assert moved_out.planned_end_date == date(2026, 12, 10)
    moved_in = proj_svc.update(part.id, ProjectUpdate(planned_end_date=date(2026, 12, 8)))
    assert moved_in.planned_end_date == date(2026, 12, 8)

    # If a task exists on Dec 8 -> Dec 8 (or Dec 7 -> Dec 8), shrinking Part end date to Dec 7 must fail
    task_svc = TaskService(db_session, current_user_id=emp.id)
    task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code=f"{part.part_number}-001",
            title="Parallel Task",
            team_id=team.id,
            estimated_hours=6.0,
            planned_start_date=date(2026, 12, 7),
            planned_end_date=date(2026, 12, 8),
        )
    )
    with pytest.raises(ValueError, match="cannot be before existing task"):
        proj_svc.update(part.id, ProjectUpdate(planned_end_date=date(2026, 12, 7)))


