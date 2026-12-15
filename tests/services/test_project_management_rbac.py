"""
Unit tests for can_manage_assigned_project() and project/part/task RBAC
covering Super Admin, FULL, ALL/COMPANY feature scope, PM, creator,
and upper reporting hierarchy managers.
"""
from __future__ import annotations

import uuid
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.hierarchy_cache import HierarchyCache
from app.core.rbac import DataAccessLevel, UserContext, can_manage_assigned_project
from app.database.base import Base
from app.database.session import get_db
from app.dependencies import get_current_user
from app.main import app
from app.models.client import Client
from app.models.department import Department
from app.models.employee import Employee
from app.models.employee_role import EmployeeRole
from app.models.feature import Feature
from app.models.module import Module
from app.models.parent_project import ParentProject
from app.models.project import Project
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.task import Task
from app.models.task_assignment import TaskAssignment
from app.models.team import Team
from app.schemas.task import TaskCreate
from app.services.task_service import TaskService


@compiles(JSONB, "sqlite")
def compile_jsonb_sqlite(element, compiler, **kw):
    return "JSON"


@pytest.fixture(name="db_session")
def fixture_db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    HierarchyCache.get_instance().invalidate()
    try:
        yield db
    finally:
        HierarchyCache.get_instance().invalidate()
        db.close()
        Base.metadata.drop_all(bind=engine)


def _make_emp(db: Session, code: str, reporting_manager_id: uuid.UUID | None = None) -> Employee:
    emp = Employee(
        id=uuid.uuid4(),
        employee_code=code,
        first_name=code,
        last_name="User",
        email=f"{code.lower()}-{uuid.uuid4().hex[:5]}@example.com",
        username=f"{code.lower()}-{uuid.uuid4().hex[:5]}",
        password_hash="hash",
        reporting_manager_id=reporting_manager_id,
        is_active=True,
    )
    db.add(emp)
    db.flush()
    return emp


def _grant_role(
    db: Session,
    emp_id: uuid.UUID,
    role_code: str,
    data_access_level: str,
    feature_scopes: dict[str, dict[str, str]],
) -> Role:
    role = Role(
        id=uuid.uuid4(),
        role_code=role_code,
        name=role_code,
        data_access_level=data_access_level,
        is_active=True,
    )
    db.add(role)
    db.flush()

    db.add(EmployeeRole(id=uuid.uuid4(), employee_id=emp_id, role_id=role.id, is_active=True))

    mod = db.query(Module).filter(Module.module_key == "pm_test").first()
    if not mod:
        mod = Module(id=uuid.uuid4(), module_key="pm_test", module_name="PM Test", display_order=99)
        db.add(mod)
        db.flush()

    for fkey, scopes in feature_scopes.items():
        feat = db.query(Feature).filter(Feature.feature_key == fkey).first()
        if not feat:
            feat = Feature(
                id=uuid.uuid4(),
                module_id=mod.id,
                feature_key=fkey,
                feature_name=fkey.title(),
                route=f"/{fkey}",
                display_order=1,
            )
            db.add(feat)
            db.flush()
        db.add(
            RolePermission(
                id=uuid.uuid4(),
                role_id=role.id,
                feature_id=feat.id,
                view_scope=scopes.get("view", "NONE"),
                create_scope=scopes.get("create", "NONE"),
                update_scope=scopes.get("update", "NONE"),
                delete_scope=scopes.get("delete", "NONE"),
            )
        )
    db.flush()
    return role


def test_can_manage_assigned_project_hierarchy_and_scopes(db_session: Session):
    root_boss = _make_emp(db_session, "ROOT")
    mid_boss = _make_emp(db_session, "MID", reporting_manager_id=root_boss.id)
    pm = _make_emp(db_session, "PM", reporting_manager_id=mid_boss.id)
    creator = _make_emp(db_session, "CREATOR")
    other = _make_emp(db_session, "OTHER")
    company_role_user = _make_emp(db_session, "COMP")
    _grant_role(
        db_session,
        company_role_user.id,
        "CUSTOM_ALL",
        "SELF",
        {"parts": {"view": "ALL", "create": "ALL", "update": "COMPANY", "delete": "ALL"}},
    )
    HierarchyCache.get_instance().invalidate()

    assert can_manage_assigned_project(
        db_session, UserContext(employee_id=pm.id), pm.id, creator.id
    )
    assert can_manage_assigned_project(
        db_session, UserContext(employee_id=creator.id), pm.id, creator.id
    )
    assert can_manage_assigned_project(
        db_session, UserContext(employee_id=mid_boss.id), pm.id, creator.id
    )
    assert can_manage_assigned_project(
        db_session, UserContext(employee_id=root_boss.id), pm.id, creator.id
    )
    assert can_manage_assigned_project(
        db_session,
        UserContext(employee_id=company_role_user.id, data_access_level=DataAccessLevel.SELF),
        pm.id,
        creator.id,
        feature_key="parts",
        action="update",
    )
    assert not can_manage_assigned_project(
        db_session,
        UserContext(employee_id=other.id, data_access_level=DataAccessLevel.SELF),
        pm.id,
        creator.id,
        feature_key="parts",
        action="update",
    )


def test_task_create_and_router_endpoints_honor_upper_managers_and_company_scope(
    db_session: Session,
):
    root_boss = _make_emp(db_session, "CEO_TOP")
    mid_boss = _make_emp(db_session, "VP_MID", reporting_manager_id=root_boss.id)
    pm = _make_emp(db_session, "PM_LEAF", reporting_manager_id=mid_boss.id)
    other_branch_assignee = _make_emp(db_session, "OTHER_EMP")
    custom_all_user = _make_emp(db_session, "CUSTOM_ADMIN")
    outsider = _make_emp(db_session, "OUTSIDER")

    all_scopes = {
        "view": "ALL",
        "create": "ALL",
        "update": "COMPANY",
        "delete": "ALL",
    }
    for e in (root_boss, mid_boss, pm, other_branch_assignee, outsider):
        _grant_role(
            db_session,
            e.id,
            f"ROLE_{e.employee_code}",
            "SELF",
            {
                "projects": {"view": "OWNED", "create": "OWNED", "update": "OWNED", "delete": "OWNED"},
                "parts": {"view": "OWNED", "create": "OWNED", "update": "OWNED", "delete": "OWNED"},
                "tasks": {"view": "OWNED", "create": "OWNED", "update": "OWNED", "delete": "OWNED"},
            },
        )
    _grant_role(
        db_session,
        custom_all_user.id,
        "CUSTOM_COMPANY_MGR",
        "SELF",
        {"projects": all_scopes, "parts": all_scopes, "tasks": all_scopes},
    )
    HierarchyCache.get_instance().invalidate()

    client = Client(id=uuid.uuid4(), name="TestCo", client_code="TC-RBAC", is_active=True)
    dept = Department(id=uuid.uuid4(), name="ENG", code="ENG-R", is_active=True)
    db_session.add_all([client, dept])
    db_session.flush()
    team = Team(id=uuid.uuid4(), team_code="TM-R", team_name="Eng Team", department_id=dept.id, is_active=True)
    db_session.add(team)
    db_session.flush()

    parent = ParentProject(
        id=uuid.uuid4(),
        name="ParentRBAC",
        client_id=client.id,
        project_manager_id=pm.id,
        department_id=dept.id,
        created_by=pm.id,
        is_active=True,
    )
    part = Project(
        id=uuid.uuid4(),
        parent_project_id=parent.id,
        project_code="PRT-RBAC-1",
        name="ParentRBAC",
        part_name="PartRBAC",
        client_id=client.id,
        project_manager_id=pm.id,
        department_id=dept.id,
        estimated_hours=40.0,
        created_by=pm.id,
        is_active=True,
    )
    task = Task(
        id=uuid.uuid4(),
        task_code="PRT-RBAC-1-001",
        title="Original Title",
        project_id=part.id,
        team_id=team.id,
        estimated_hours=5.0,
        status="NOT_STARTED",
        created_by=pm.id,
        is_active=True,
    )
    db_session.add_all([parent, part, task])
    db_session.flush()
    db_session.add(
        TaskAssignment(
            id=uuid.uuid4(),
            task_id=task.id,
            employee_id=other_branch_assignee.id,
            assigned_hours=5.0,
            status="ASSIGNED",
        )
    )
    db_session.commit()

    task_svc = TaskService(db_session, current_user_id=root_boss.id)
    created = task_svc.create(
        TaskCreate(
            project_id=part.id,
            task_code="PRT-RBAC-1-002",
            title="Boss Created Task",
            team_id=team.id,
            estimated_hours=4.0,
        ),
        user_context=UserContext(employee_id=root_boss.id, data_access_level=DataAccessLevel.SELF),
    )
    assert created.task_code == "PRT-RBAC-1-002"

    with pytest.raises(ValueError, match="not a member"):
        task_svc.create(
            TaskCreate(
                project_id=part.id,
                task_code="PRT-RBAC-1-003",
                title="Outsider Task",
                team_id=team.id,
                estimated_hours=4.0,
            ),
            user_context=UserContext(employee_id=outsider.id, data_access_level=DataAccessLevel.SELF),
        )

    active_user = {"id": str(root_boss.id)}
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_current_user] = lambda: active_user["id"]
    try:
        http = TestClient(app)

        r = http.put(f"/api/v1/projects/{parent.id}", json={"description": "By Root Boss"})
        assert r.status_code == 200, r.text
        r = http.put(f"/api/v1/parts/{part.id}", json={"part_name": "UpdatedByBoss"})
        assert r.status_code == 200, r.text
        r = http.patch(f"/api/v1/parts/{part.id}/status", json={"status": "In Progress"})
        assert r.status_code == 200, r.text
        r = http.put(f"/api/v1/tasks/{task.id}", json={"title": "EditedByRootBoss"})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["task"]["title"] == "EditedByRootBoss"

        active_user["id"] = str(custom_all_user.id)
        assert http.put(f"/api/v1/projects/{parent.id}", json={"description": "By CustomAll"}).status_code == 200
        assert http.put(f"/api/v1/parts/{part.id}", json={"part_name": "ByCustomAll"}).status_code == 200
        r = http.put(f"/api/v1/tasks/{task.id}", json={"title": "EditedByCustomAll"})
        assert r.status_code == 200, r.text
        assert r.json()["data"]["task"]["title"] == "EditedByCustomAll"

        active_user["id"] = str(other_branch_assignee.id)
        r = http.put(
            f"/api/v1/tasks/{task.id}",
            json={"title": "ShouldNotChange", "remarks": "Assignee note"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["data"]["task"]["title"] == "EditedByCustomAll"
        assert r.json()["data"]["task"]["remarks"] == "Assignee note"

        active_user["id"] = str(outsider.id)
        assert http.put(f"/api/v1/projects/{parent.id}", json={"description": "Hack"}).status_code == 403
        assert http.put(f"/api/v1/parts/{part.id}", json={"part_name": "Hack"}).status_code == 403
        assert http.patch(f"/api/v1/parts/{part.id}/status", json={"status": "On Hold"}).status_code == 403
        assert http.put(f"/api/v1/tasks/{task.id}", json={"title": "Hack"}).status_code == 403
    finally:
        app.dependency_overrides.clear()
