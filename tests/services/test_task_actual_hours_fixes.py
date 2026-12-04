from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import redis as redis_lib

from app.core import redis as app_redis
from app.models.task import Task
from app.models.task_work_session import TaskWorkSession
from app.models.time_entry import TimeEntry
from app.services.time_entry_service import TimeEntryService
from app.services.work_session_service import WorkSessionService
from tests.conftest import (
    TEST_EMPLOYEE_ID,
    TEST_PROJECT_ID,
    TEST_SESSION_ID,
    TEST_TASK_ID,
    make_mock_task,
    make_mock_task_work_session,
    make_mock_time_entry,
)


class TestCompleteSessionActualHoursOrder:
    def test_generates_time_entry_before_recomputing_actual_hours(self, mock_db):
        """Time entry must be flushed before task.actual_hours is recomputed."""
        past = datetime.now(timezone.utc) - timedelta(minutes=30)
        session = make_mock_task_work_session(
            status="RUNNING",
            start_time=past,
            duration_minutes=0,
            project_id=TEST_PROJECT_ID,
            task_id=TEST_TASK_ID,
        )
        task = make_mock_task(id=TEST_TASK_ID, project_id=TEST_PROJECT_ID, status="IN_PROGRESS")
        mock_db.get.side_effect = lambda model, pk: {
            TaskWorkSession: session,
            Task: task,
        }.get(model)

        call_order: list[str] = []
        svc = WorkSessionService(db=mock_db, current_user_id=TEST_EMPLOYEE_ID)

        with (
            patch.object(
                svc,
                "_generate_time_entry_from_session",
                side_effect=lambda s: call_order.append("generate_entry"),
            ),
            patch.object(
                svc,
                "_recompute_task_actual_hours",
                side_effect=lambda tid: call_order.append("recompute_hours"),
            ),
            patch.object(svc, "_trigger_project_recalc"),
            patch.object(svc, "_build_read", return_value=session),
        ):
            svc.complete_session(TEST_SESSION_ID, mark_task_complete=True)

        assert call_order == ["generate_entry", "recompute_hours"]
        assert task.status == "COMPLETED"
        assert task.progress == 1.0


class TestSubMinuteAndSameDaySessions:
    def test_sub_minute_completed_session_logs_minimum_hours(self, mock_db):
        """A completed session lasting >= 1s with 0 whole minutes logs 0.01h."""
        now = datetime.now(timezone.utc)
        session = make_mock_task_work_session(
            status="COMPLETED",
            start_time=now - timedelta(seconds=30),
            end_time=now,
            duration_minutes=0,
        )
        mock_db.scalar.return_value = None  # no existing entry for this day

        svc = WorkSessionService(db=mock_db, current_user_id=TEST_EMPLOYEE_ID)
        svc._generate_time_entry_from_session(session)

        added_entries = [
            call.args[0]
            for call in mock_db.add.call_args_list
            if isinstance(call.args[0], TimeEntry)
        ]
        assert len(added_entries) == 1
        assert added_entries[0].hours_spent == 0.01
        assert added_entries[0].status == "DRAFT"

    def test_zero_second_session_does_not_create_entry(self, mock_db):
        """A 0-second session creates no time entry."""
        now = datetime.now(timezone.utc)
        session = make_mock_task_work_session(
            status="COMPLETED",
            start_time=now,
            end_time=now,
            duration_minutes=0,
        )

        svc = WorkSessionService(db=mock_db, current_user_id=TEST_EMPLOYEE_ID)
        svc._generate_time_entry_from_session(session)

        assert not mock_db.add.called

    def test_merges_into_existing_same_day_time_entry(self, mock_db):
        """Second session on the same task and day adds to the existing TimeEntry."""
        other_session_id = uuid.uuid4()
        now = datetime.now(timezone.utc)
        session = make_mock_task_work_session(
            id=TEST_SESSION_ID,
            status="COMPLETED",
            start_time=now - timedelta(minutes=30),
            end_time=now,
            duration_minutes=30,
        )
        existing_entry = make_mock_time_entry(
            hours_spent=1.0,
            description=f"Session: {other_session_id}",
            status="DRAFT",
        )
        mock_db.scalar.return_value = existing_entry

        svc = WorkSessionService(db=mock_db, current_user_id=TEST_EMPLOYEE_ID)
        svc._generate_time_entry_from_session(session)

        added_entries = [
            call.args[0]
            for call in mock_db.add.call_args_list
            if isinstance(call.args[0], TimeEntry)
        ]
        assert len(added_entries) == 0
        assert existing_entry.hours_spent == 1.5
        assert f"Session: {TEST_SESSION_ID}" in existing_entry.description

    def test_same_session_is_idempotent_when_already_merged(self, mock_db):
        """Re-processing the same session ID must not double-count hours."""
        now = datetime.now(timezone.utc)
        session = make_mock_task_work_session(
            id=TEST_SESSION_ID,
            status="COMPLETED",
            start_time=now - timedelta(minutes=30),
            end_time=now,
            duration_minutes=30,
        )
        existing_entry = make_mock_time_entry(
            hours_spent=0.5,
            description=f"Session: {TEST_SESSION_ID}",
            status="DRAFT",
        )
        mock_db.scalar.return_value = existing_entry

        svc = WorkSessionService(db=mock_db, current_user_id=TEST_EMPLOYEE_ID)
        svc._generate_time_entry_from_session(session)

        assert existing_entry.hours_spent == 0.5


class TestTimeEntryActualHoursAndSubmitWeek:
    def test_compute_task_actual_hours_excludes_only_rejected(self, mock_db):
        """Unified helper rounds sum of non-REJECTED entries and updates task."""
        task = make_mock_task(id=TEST_TASK_ID, actual_hours=0.0)
        mock_db.scalar.return_value = 3.256
        mock_db.get.return_value = task

        result = TimeEntryService.compute_task_actual_hours(mock_db, TEST_TASK_ID)

        assert result is task
        assert task.actual_hours == 3.26
        assert mock_db.flush.called

        compiled_sql = str(mock_db.scalar.call_args.args[0])
        assert "REJECTED" in compiled_sql or "NOT IN" in compiled_sql.upper()

    def test_submit_week_recomputes_task_actual_hours(self, mock_db):
        """submit_week must recompute actual_hours for every touched task."""
        entry = make_mock_time_entry(task_id=TEST_TASK_ID, status="DRAFT", hours_spent=2.5)
        mock_db.scalars.return_value.all.return_value = [entry]

        svc = TimeEntryService(db=mock_db, current_user_id=TEST_EMPLOYEE_ID)
        with (
            patch(
                "app.services.approval_service.ApprovalService.initialize_approval_flow",
                side_effect=ValueError("no workflow"),
            ),
            patch.object(svc, "_recompute_task_actual_hours") as mock_recompute,
        ):
            count = svc.submit_week(date(2026, 11, 30), date(2026, 12, 6))

        assert count == 1
        assert entry.status == "SUBMITTED"
        mock_recompute.assert_called_once_with(TEST_TASK_ID)
        assert mock_db.commit.called


class TestRedisCircuitBreaker:
    def test_circuit_breaker_skips_repeated_calls_after_timeout(self):
        fake_client = MagicMock()
        fake_client.delete.side_effect = redis_lib.exceptions.TimeoutError("Timeout")
        fake_client.scan_iter.side_effect = redis_lib.exceptions.TimeoutError("Timeout")

        orig_client = app_redis.redis_client
        orig_until = app_redis._circuit_open_until
        try:
            app_redis.redis_client = fake_client
            app_redis._circuit_open_until = 0.0

            # First failure trips the circuit breaker (1 Redis call)
            assert app_redis.delete_cache("k1") is False
            assert fake_client.delete.call_count == 1

            # Subsequent calls short-circuit immediately without hitting Redis
            assert app_redis.delete_cache("k2") is False
            assert app_redis.delete_keys_by_pattern("erp:dashboard:*") is False
            assert app_redis.get_cache("k3") is None
            assert app_redis.set_cache("k4", "val") is False

            assert fake_client.delete.call_count == 1
            assert fake_client.scan_iter.call_count == 0
            assert fake_client.get.call_count == 0
            assert fake_client.set.call_count == 0
        finally:
            app_redis.redis_client = orig_client
            app_redis._circuit_open_until = orig_until
