from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo
from unittest.mock import MagicMock

import pytest

from app.services.dashboard.employee_performance_service import calculate_performance_score
from app.services.productivity.kpi_calculator import KPICalculator


def _query_result(rows):
    result = MagicMock()
    result.all.return_value = rows
    return result


def test_performance_score_uses_rank_weights():
    assert calculate_performance_score(100, 80, 50, 0) == 74.0


def test_performance_score_renormalizes_when_a_metric_is_unavailable():
    assert calculate_performance_score(None, 80, 50, 100) == 73.3
    assert calculate_performance_score(None, None, None, None) is None


def test_productivity_score_uses_attendance_and_work_sessions_for_selected_period():
    employee_id = uuid4()
    period_day = date(2026, 1, 5)
    local_tz = ZoneInfo("Asia/Kolkata")
    attendance = SimpleNamespace(
        employee_id=employee_id,
        date=period_day,
        clock_in=datetime(2026, 1, 5, 9, tzinfo=local_tz),
        clock_out=datetime(2026, 1, 5, 17, tzinfo=local_tz),
    )
    employee_break = SimpleNamespace(
        employee_id=employee_id,
        date=period_day,
        break_start=datetime(2026, 1, 5, 13, tzinfo=local_tz),
        break_end=datetime(2026, 1, 5, 14, tzinfo=local_tz),
    )
    work_session = SimpleNamespace(
        employee_id=employee_id,
        start_time=datetime(2026, 1, 5, 10, tzinfo=local_tz),
        status="COMPLETED",
        active_segments=[
            {
                "start": datetime(2026, 1, 5, 10, tzinfo=local_tz).isoformat(),
                "end": datetime(2026, 1, 5, 12, tzinfo=local_tz).isoformat(),
            },
            {
                "start": datetime(2026, 1, 5, 14, tzinfo=local_tz).isoformat(),
                "end": datetime(2026, 1, 5, 16, tzinfo=local_tz).isoformat(),
            },
        ],
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _query_result([attendance]),
        _query_result([employee_break]),
        _query_result([work_session]),
    ]

    scores = KPICalculator.calculate_productivity_percentage_batch(
        db,
        [employee_id],
        period_day,
        period_day,
        datetime(2026, 1, 5, 12, tzinfo=timezone.utc),
    )

    assert scores[employee_id] == pytest.approx(57.1)


def test_productivity_score_is_unavailable_without_organization_time():
    employee_id = uuid4()
    db = MagicMock()
    db.scalars.side_effect = [
        _query_result([]),
        _query_result([]),
        _query_result([]),
    ]

    scores = KPICalculator.calculate_productivity_percentage_batch(
        db,
        [employee_id],
        date(2026, 1, 5),
        date(2026, 1, 5),
        datetime(2026, 1, 5, 12, tzinfo=timezone.utc),
    )

    assert scores[employee_id] is None
