"""Tests verifying that editing a Part's number/names reflects on connected tasks."""
from __future__ import annotations

import uuid
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

from app.database.base import Base
from app.models.client import Client
from app.models.department import Department
from app.models.employee import Employee
from app.models.task import Task
from app.models.team import Team
from app.routers.task import get_next_task_code
from app.schemas.project import ProjectCreate, ProjectUpdate
from app.schemas.task import TaskCreate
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


def _seed_part(db_session: Session, part_number: str = "001"):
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
        last_name="Engineer",
        email=f"eng-{uuid.uuid4().hex[:6]}@company.com",
        username=f"eng-{uuid.uuid4().hex[:6]}",
        password_hash="hash",
        department_id=dept.id,
        is_active=True,
    )
    client = Client(
        id=uuid.uuid4(),
        name="Sync Client",
        client_code=f"SC-{uuid.uuid4().hex[:6]}",
        is_active=True,
    )
    team = Team(
        id=uuid.uuid4(),
        team_code=f"TM-{uuid.uuid4().hex[:4]}",
        team_name="CAD Team",
        department_id=dept.id,
        is_active=True,
    )
    db_session.add_all([emp, client, team])
    db_session.flush()

    proj_svc = ProjectService(db_session, current_user_id=emp.id)
    part = proj_svc.create(
        ProjectCreate(
            part_number=part_number,
            name="Package Alpha",
            part_name="Bracket Assembly",
            client_id=client.id,
            department_id=dept.id,
            status="Yet To Start",
            priority="MEDIUM",
            estimated_hours=40.0,
        )
    )
    return emp, part, team, proj_svc


def test_editing_part_number_and_names_syncs_connected_tasks(db_session: Session):
    emp, part, team, proj_svc = _seed_part(db_session, part_number="001")
    task_svc = TaskService(db_session, current_user_id=emp.id)

    t1 = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code="001-001",
            title="Design Modeling",
            team_id=team.id,
            estimated_hours=8.0,
        )
    )
    t2 = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code="001-002",
            title="Drafting",
            team_id=team.id,
            estimated_hours=8.0,
        )
    )
    # Split child task and inactive task should also have their prefix updated
    t3_split = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code="001-001-S1",
            title="Design Modeling - Split",
            team_id=team.id,
            estimated_hours=4.0,
        )
    )
    t4_inactive = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code="001-003",
            title="Archived Task",
            team_id=team.id,
            estimated_hours=4.0,
        )
    )
    task_svc.delete(t4_inactive.id)

    updated_part = proj_svc.update(
        part.id,
        ProjectUpdate(
            part_number="002",
            part_name="Updated Housing",
            name="Package Beta",
        ),
    )
    assert updated_part.part_number == "002"
    assert updated_part.part_name == "Updated Housing"
    assert updated_part.name == "Package Beta"

    # Individual task read reflects new task_code, part_number, part_name, and project_name
    r1 = task_svc.get_by_id(t1.id)
    r2 = task_svc.get_by_id(t2.id)
    r3 = task_svc.get_by_id(t3_split.id)
    assert r1.task_code == "002-001"
    assert r2.task_code == "002-002"
    assert r3.task_code == "002-001-S1"
    for resp in (r1, r2, r3):
        assert resp.part_number == "002"
        assert resp.part_name == "Updated Housing"
        assert resp.project_name == "Package Beta"

    # Inactive task was also renamed so unique constraint / next-code stay consistent
    db_inactive = db_session.get(Task, t4_inactive.id)
    assert db_inactive is not None
    assert db_inactive.task_code == "002-003"

    # List & by-project queries return updated fields and search works by new part number/name
    tasks_all, total = task_svc.get_all(search="Updated Housing")
    assert total == 3
    assert {t.task_code for t in tasks_all} == {"002-001", "002-002", "002-001-S1"}
    assert all(t.part_number == "002" and t.part_name == "Updated Housing" for t in tasks_all)

    by_proj = task_svc.get_by_project(part.id)
    assert {t.task_code for t in by_proj} == {"002-001", "002-002", "002-001-S1"}
    assert all(t.part_number == "002" and t.project_name == "Package Beta" for t in by_proj)

    # Next task code uses the new part number and highest suffix
    next_code_resp = get_next_task_code(part.id, db=db_session)
    assert next_code_resp.data["next_code"] == "002-004"


def test_overlapping_prefix_rename_succeeds_atomically(db_session: Session):
    emp, part, team, proj_svc = _seed_part(db_session, part_number="A")
    task_svc = TaskService(db_session, current_user_id=emp.id)

    t1 = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code="A-001",
            title="Parent",
            team_id=team.id,
            estimated_hours=4.0,
        )
    )
    t2 = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code="A-001-001",
            title="Nested",
            team_id=team.id,
            estimated_hours=4.0,
        )
    )

    # Renaming "A" -> "A-001" causes t1 target ("A-001-001") to overlap with t2's old code
    proj_svc.update(part.id, ProjectUpdate(part_number="A-001"))

    assert task_svc.get_by_id(t1.id).task_code == "A-001-001"
    assert task_svc.get_by_id(t2.id).task_code == "A-001-001-001"


def test_part_number_rename_collision_rolls_back(db_session: Session):
    emp, part, team, proj_svc = _seed_part(db_session, part_number="001")
    task_svc = TaskService(db_session, current_user_id=emp.id)

    t1 = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code="001-001",
            title="Standard Task",
            team_id=team.id,
            estimated_hours=4.0,
        )
    )
    t_custom = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code="002-001",
            title="Pre-existing Custom Code",
            team_id=team.id,
            estimated_hours=4.0,
        )
    )

    with pytest.raises(ValueError, match="already exists in this part"):
        proj_svc.update(part.id, ProjectUpdate(part_number="002"))

    # Part and tasks remain unchanged
    assert proj_svc.get_by_id(part.id).part_number == "001"
    assert task_svc.get_by_id(t1.id).task_code == "001-001"
    assert task_svc.get_by_id(t_custom.id).task_code == "002-001"
