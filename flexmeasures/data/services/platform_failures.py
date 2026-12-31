"""Tell apart the jobs that failed because of the platform they ran on from the jobs that failed by themselves.

A job whose worker disappeared, or which lost its connection to the database, most likely succeeds when it is run again,
while a job that misses data or takes too long most likely fails again.
"""

from __future__ import annotations

import re

from rq.exceptions import AbandonedJobError

# A lost worker is made up for once only, as the job itself may have taken the worker down, for instance by using up the memory.
MAX_RETRIES_AFTER_LOST_WORKER = 1
MAX_RETRIES_AFTER_LOST_CONNECTION = 2

LOST_WORKER = AbandonedJobError.__name__

# The errors by which the database driver says that the connection failed, or that the transaction was the victim of a deadlock.
# A query that took too long (QueryCanceled) is left out on purpose, as it most likely takes too long again.
PASSING_DATABASE_ERRORS = frozenset(
    {
        "OperationalError",
        "AdminShutdown",
        "CannotConnectNow",
        "ConnectionDoesNotExist",
        "ConnectionException",
        "ConnectionFailure",
        "ConnectionTimeout",
        "CrashShutdown",
        "DeadlockDetected",
    }
)
# Redis errors are recorded by their full name (see `name_error_type`).
PASSING_REDIS_ERRORS = frozenset(
    {
        "redis.exceptions.BusyLoadingError",
        "redis.exceptions.ConnectionError",
        "redis.exceptions.TimeoutError",
    }
)

# SQLAlchemy starts the message of a database error with the driver's own error, such as "(psycopg.errors.DeadlockDetected)".
DRIVER_ERROR_PATTERN = re.compile(r"\(psycopg2?(?:\.errors)?\.(\w+)\)")


def name_error_type(error_type: type[BaseException]) -> str:
    """Name a type of error the way it is recorded on a failed job.

    Redis errors get their full name, as they share the names of Python's own ConnectionError and TimeoutError,
    which a job may just as well get from an outside API.
    """
    if error_type.__module__ == "redis.exceptions":
        return f"{error_type.__module__}.{error_type.__name__}"
    return error_type.__name__


def max_retries_after_platform_failure(
    error_type: str | None, error_message: str | None
) -> int:
    """Return how often to retry a job that failed on this error, however few retries were asked for.

    That is 0 for any error that is not known to come from the platform, including a killed work-horse,
    which is most often killed for the memory its own job used.
    This goes by the type and message of the error, as those are all that is left of it once it is recorded.
    """
    if error_type == LOST_WORKER:
        return MAX_RETRIES_AFTER_LOST_WORKER
    if error_type in PASSING_REDIS_ERRORS:
        return MAX_RETRIES_AFTER_LOST_CONNECTION
    driver_error = DRIVER_ERROR_PATTERN.match(error_message or "")
    if (
        driver_error.group(1) if driver_error else error_type
    ) in PASSING_DATABASE_ERRORS:
        return MAX_RETRIES_AFTER_LOST_CONNECTION
    return 0
