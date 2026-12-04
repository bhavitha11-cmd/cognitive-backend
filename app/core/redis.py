import logging
import threading
import time
import redis
from sqlalchemy import event
from app.core.config import settings
from app.models.project import Project
from app.models.task import Task
from app.models.time_entry import TimeEntry

logger = logging.getLogger("uvicorn.error")

_REDIS_COOLDOWN_SECONDS = 30.0
_circuit_lock = threading.Lock()
_circuit_open_until: float = 0.0

try:
    # Initialize the Redis connection pool with fast fail timeouts
    redis_client = redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=0.5,
        socket_timeout=0.5,
    )
except Exception as e:
    logger.error(f"[Redis] Initialization failed: {e}")
    redis_client = None


def _is_redis_ready() -> bool:
    """Return True if Redis client is configured and circuit breaker is closed."""
    if not redis_client:
        return False
    return time.monotonic() >= _circuit_open_until


def _trip_circuit(operation: str, err: Exception) -> None:
    """Open the circuit breaker briefly so repeated cache calls fail fast."""
    global _circuit_open_until
    with _circuit_lock:
        now = time.monotonic()
        already_open = now < _circuit_open_until
        _circuit_open_until = now + _REDIS_COOLDOWN_SECONDS
    if not already_open:
        logger.warning(
            f"[Redis] Connection error during {operation}: {err}. "
            f"Bypassing cache for {_REDIS_COOLDOWN_SECONDS:.0f}s."
        )


def get_cache(key: str) -> str | None:
    """Retrieve value from cache. Returns None on cache miss or connection error."""
    if not _is_redis_ready():
        return None
    try:
        return redis_client.get(key)
    except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as ce:
        _trip_circuit("get", ce)
        return None
    except Exception as e:
        logger.error(f"[Redis] Error getting cache for key {key}: {e}")
        return None


def set_cache(key: str, value: str, ttl: int = 30) -> bool:
    """Store value in cache. Returns True on success, False otherwise."""
    if not _is_redis_ready():
        return False
    try:
        redis_client.set(key, value, ex=ttl)
        return True
    except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as ce:
        _trip_circuit("set", ce)
        return False
    except Exception as e:
        logger.error(f"[Redis] Error setting cache for key {key}: {e}")
        return False


def delete_cache(key: str) -> bool:
    """Delete a key from cache. Returns True on success, False otherwise."""
    if not _is_redis_ready():
        return False
    try:
        redis_client.delete(key)
        return True
    except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as ce:
        _trip_circuit("delete", ce)
        return False
    except Exception as e:
        logger.error(f"[Redis] Error deleting cache key {key}: {e}")
        return False


def delete_keys_by_pattern(pattern: str) -> bool:
    """Delete keys matching a wildcard pattern using non-blocking SCAN."""
    if not _is_redis_ready():
        return False
    try:
        keys = list(redis_client.scan_iter(match=pattern, count=100))
        if keys:
            redis_client.delete(*keys)
            logger.info(f"[Redis] Invalidated {len(keys)} keys with pattern: {pattern}")
        return True
    except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as ce:
        _trip_circuit("pattern delete", ce)
        return False
    except Exception as e:
        logger.error(f"[Redis] Error deleting cache keys pattern {pattern}: {e}")
        return False


def _invalidate_dashboard_cache(
    project_id,
    include_team_leader: bool = False,
    employee_id=None,
    include_all_employees: bool = False,
) -> None:
    """Invalidate dashboard cache keys affected by project/task/time-entry writes."""
    if not _is_redis_ready():
        return
    if project_id:
        delete_cache(f"erp:dashboard:project:{project_id}:summary")
        delete_cache(f"erp:dashboard:project:{project_id}:charts")
    delete_keys_by_pattern("erp:dashboard:executive:*")
    if include_team_leader:
        delete_keys_by_pattern("erp:dashboard:team-leader:*")
    if include_all_employees:
        delete_keys_by_pattern("erp:dashboard:employee:*")
    elif employee_id:
        delete_keys_by_pattern(f"erp:dashboard:employee:{employee_id}:*")
    delete_keys_by_pattern("erp:dashboard:performance:rankings*")


# --- SQLAlchemy Automatic Invalidation Listeners ---

@event.listens_for(Project, 'after_update')
def receive_project_after_update(mapper, connection, target):
    logger.info(f"[Cache Invalidation] Project {target.id} updated. Invalidating keys.")
    _invalidate_dashboard_cache(target.id)


@event.listens_for(Task, 'after_insert')
@event.listens_for(Task, 'after_update')
def receive_task_after_write(mapper, connection, target):
    logger.info(f"[Cache Invalidation] Task {target.id} modified. Invalidating keys.")
    _invalidate_dashboard_cache(
        target.project_id,
        include_team_leader=True,
        include_all_employees=True,
    )


@event.listens_for(TimeEntry, 'after_insert')
@event.listens_for(TimeEntry, 'after_update')
def receive_time_entry_after_write(mapper, connection, target):
    logger.info(f"[Cache Invalidation] Time entry {target.id} modified. Invalidating keys.")
    _invalidate_dashboard_cache(
        target.project_id,
        include_team_leader=True,
        employee_id=target.employee_id,
    )


def check_redis_connectivity() -> bool:
    """Test connection to the Redis server. Returns True if reachable, False otherwise."""
    if not redis_client:
        return False
    try:
        ok = bool(redis_client.ping())
        if ok:
            with _circuit_lock:
                global _circuit_open_until
                _circuit_open_until = 0.0
        return ok
    except Exception as e:
        logger.error(f"[Redis] Connectivity check failed: {e}")
        return False
