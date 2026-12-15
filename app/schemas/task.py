import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

VALID_TASK_STATUSES = {"NOT_STARTED", "IN_PROGRESS", "ON_HOLD", "COMPLETED", "CANCELLED", "REOPENED"}
VALID_PRIORITIES = {"LOW", "MEDIUM", "HIGH", "CRITICAL"}
VALID_DEPT_CATS = {"CAD", "CAM", "GEN", "SALES", "ADMIN", "MKRT", "SUPRT"}


class TaskCreate(BaseModel):
    task_code: str = Field(min_length=1, max_length=100)
    project_id: uuid.UUID
    team_id: uuid.UUID | None = None
    parent_task_id: uuid.UUID | None = None
    title: str = Field(min_length=1, max_length=500)
    description: str | None = Field(None, max_length=5000)
    scope_of_work_id: uuid.UUID | None = None
    department_category: str | None = None
    status: str = "NOT_STARTED"
    priority: str = "MEDIUM"
    estimated_hours: float = Field(0, ge=0)
    planned_start_date: date | None = None
    planned_end_date: date | None = None
    received_date: date | None = None
    planned_delivery_date: date | None = None
    remarks: str | None = Field(None, max_length=5000)
    assigned_employee_id: uuid.UUID | None = None

    @field_validator("department_category")
    @classmethod
    def validate_dept_cat(cls, v: str | None) -> str | None:
        if v is not None and len(v) > 10:
            raise ValueError("department_category must be at most 10 characters")
        return v

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str) -> str:
        if v not in VALID_TASK_STATUSES:
            raise ValueError(f"status must be one of {sorted(VALID_TASK_STATUSES)}")
        return v

    @field_validator("priority")
    @classmethod
    def validate_priority(cls, v: str) -> str:
        if v not in VALID_PRIORITIES:
            raise ValueError(f"priority must be one of {sorted(VALID_PRIORITIES)}")
        return v


class TaskUpdate(BaseModel):
    task_code: str | None = Field(default=None, min_length=1, max_length=100)
    title: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(None, max_length=5000)
    parent_task_id: uuid.UUID | None = None
    team_id: uuid.UUID | None = None
    scope_of_work_id: uuid.UUID | None = None
    department_category: str | None = None
    status: str | None = None
    priority: str | None = None
    estimated_hours: float | None = Field(None, ge=0)
    planned_start_date: date | None = None
    planned_end_date: date | None = None
    actual_start_date: date | None = None
    actual_end_date: date | None = None
    received_date: date | None = None
    planned_delivery_date: date | None = None
    actual_delivery_date: date | None = None
    progress: float | None = Field(None, ge=0, le=100)
    remarks: str | None = Field(None, max_length=5000)
    is_active: bool | None = None
    assigned_employee_id: uuid.UUID | None = None

    @field_validator("department_category")
    @classmethod
    def validate_dept_cat(cls, v: str | None) -> str | None:
        if v is not None and len(v) > 10:
            raise ValueError("department_category must be at most 10 characters")
        return v

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str | None) -> str | None:
        if v is not None and v not in VALID_TASK_STATUSES:
            raise ValueError(f"status must be one of {sorted(VALID_TASK_STATUSES)}")
        return v

    @field_validator("priority")
    @classmethod
    def validate_priority(cls, v: str | None) -> str | None:
        if v is not None and v not in VALID_PRIORITIES:
            raise ValueError(f"priority must be one of {sorted(VALID_PRIORITIES)}")
        return v


class TaskStatusUpdate(BaseModel):
    status: str
    progress: float | None = None

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str) -> str:
        if v not in VALID_TASK_STATUSES:
            raise ValueError(f"status must be one of {sorted(VALID_TASK_STATUSES)}")
        return v


class TaskAssignmentCreate(BaseModel):
    employee_id: uuid.UUID
    assigned_hours: float = Field(0, ge=0)
    planned_start_date: date | None = None
    planned_end_date: date | None = None
    notes: str | None = Field(None, max_length=5000)


class TaskAssignmentUpdate(BaseModel):
    assigned_hours: float | None = Field(None, ge=0)
    status: str | None = None
    planned_start_date: date | None = None
    planned_end_date: date | None = None
    actual_start_date: date | None = None
    actual_end_date: date | None = None
    notes: str | None = Field(None, max_length=5000)

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str | None) -> str | None:
        valid = {"ASSIGNED", "IN_PROGRESS", "COMPLETED", "CANCELLED"}
        if v is not None and v not in valid:
            raise ValueError(f"status must be one of {sorted(valid)}")
        return v


class TaskAssignmentResponse(BaseModel):
    id: uuid.UUID
    task_id: uuid.UUID
    employee_id: uuid.UUID | None
    employee_name: str | None = None
    employee_code: str | None = None
    assigned_by: uuid.UUID | None
    assigned_hours: float
    planned_start_date: date | None
    planned_end_date: date | None
    actual_start_date: date | None
    actual_end_date: date | None
    status: str
    assigned_at: datetime | None
    completed_at: datetime | None
    notes: str | None

    model_config = ConfigDict(from_attributes=True)


class TaskResponse(BaseModel):
    id: uuid.UUID
    task_code: str
    title: str
    description: str | None
    project_id: uuid.UUID
    project_name: str | None = None
    part_number: str | None = None
    part_name: str | None = None
    team_id: uuid.UUID
    team_name: str | None = None
    team_code: str | None = None
    parent_task_id: uuid.UUID | None
    scope_of_work_id: uuid.UUID | None
    scope_name: str | None = None
    department_category: str | None
    status: str
    priority: str
    estimated_hours: float
    actual_hours: float = 0.0
    planned_start_date: date | None
    planned_end_date: date | None
    actual_start_date: date | None
    actual_end_date: date | None
    received_date: date | None
    planned_delivery_date: date | None
    actual_delivery_date: date | None
    progress: float
    remarks: str | None
    is_active: bool
    rework_count: int = 0
    total_rework_hours: float = 0.0
    original_estimated_hours: float | None = None
    assignments: list[TaskAssignmentResponse] = []
    created_at: datetime | None

    model_config = ConfigDict(from_attributes=True)


class TaskListResponse(BaseModel):
    id: uuid.UUID
    task_code: str
    title: str
    project_id: uuid.UUID
    project_name: str | None = None
    part_number: str | None = None
    part_name: str | None = None
    team_id: uuid.UUID
    team_name: str | None = None
    team_code: str | None = None
    department_category: str | None
    status: str
    priority: str
    estimated_hours: float
    actual_hours: float = 0.0
    progress: float
    planned_start_date: date | None
    planned_end_date: date | None
    actual_start_date: date | None = None
    actual_end_date: date | None = None
    planned_delivery_date: date | None
    actual_delivery_date: date | None
    rework_count: int = 0
    total_rework_hours: float = 0.0
    assignee_count: int = 0
    is_active: bool = True
    assignments: list[TaskAssignmentResponse] = []

    model_config = ConfigDict(from_attributes=True)
