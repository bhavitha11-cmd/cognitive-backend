from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.dependencies import get_current_user
from app.routers import analytics, dashboard_analytics


def _route_dependencies(router, path: str):
    for route in router.routes:
        if getattr(route, "path", None) == path:
            return [
                dep.dependency
                for dep in route.dependencies
                if dep.dependency is not get_current_user
            ]
    raise AssertionError(f"Route {path!r} not found on router {router.prefix!r}")


def _check_route(router, path: str, allowed_keys: set[str]):
    user_id = str(uuid.uuid4())
    mock_db = MagicMock()
    deps = _route_dependencies(router, path)
    assert deps, f"Expected permission dependencies on {path}"

    def _has_perm(self, uid, feature_key, action):
        return feature_key in allowed_keys and action == "view"

    with patch("app.services.auth_engine_service.AuthorizationEngine.has_permission", _has_perm):
        for dep in deps:
            result = dep(current_user_id=user_id, db=mock_db)
            assert result == user_id


def test_analytics_routes_allow_dashboard_feature_keys():
    for path in (
        "/analytics/dashboard",
        "/analytics/plan-vs-actual",
        "/analytics/utilization",
        "/analytics/department-load",
        "/analytics/client-performance",
        "/analytics/scope-distribution",
    ):
        for key in ("private_dashboard", "executive_dashboard", "advanced_dashboard", "reports"):
            _check_route(analytics.router, path, {key})

        with pytest.raises(HTTPException) as exc:
            _check_route(analytics.router, path, {"my_dashboard"})
        assert exc.value.status_code == 403


def test_analytics_deadlines_allow_team_leader_and_calendar():
    for path in ("/analytics/overdue-tasks", "/analytics/upcoming-deadlines"):
        for key in ("team_leader_dashboard", "calendar", "private_dashboard"):
            _check_route(analytics.router, path, {key})


def test_dashboard_analytics_specific_feature_keys():
    _check_route(dashboard_analytics.router, "/dashboard-analytics/executive/summary", {"executive_dashboard"})
    with pytest.raises(HTTPException) as exc:
        _check_route(dashboard_analytics.router, "/dashboard-analytics/executive/summary", {"private_dashboard"})
    assert exc.value.status_code == 403

    _check_route(dashboard_analytics.router, "/dashboard-analytics/team-leader/summary", {"team_leader_dashboard"})
    with pytest.raises(HTTPException) as exc:
        _check_route(dashboard_analytics.router, "/dashboard-analytics/team-leader/summary", {"my_dashboard"})
    assert exc.value.status_code == 403

    _check_route(dashboard_analytics.router, "/dashboard-analytics/employee/summary", {"my_dashboard"})
    _check_route(dashboard_analytics.router, "/dashboard-analytics/performance/rankings", {"employee_performance"})
    _check_route(dashboard_analytics.router, "/dashboard-analytics/employee-load", {"employee_load_chart"})
