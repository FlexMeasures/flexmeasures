"""Tests for telling the failures of the platform apart from those of the job itself."""

from __future__ import annotations

import psycopg
import pytest
import redis
from rq.exceptions import AbandonedJobError
from rq.timeouts import JobTimeoutException
from sqlalchemy.exc import DBAPIError

from flexmeasures.data.services.platform_failures import (
    max_retries_after_platform_failure,
    name_error_type,
)


def _as_raised_by_sqlalchemy(error: psycopg.Error) -> DBAPIError:
    """Wrap a driver error the way SQLAlchemy does when a statement fails on it."""
    return DBAPIError.instance("SELECT 1", {}, error, psycopg.Error)


@pytest.mark.parametrize(
    "error, max_retries",
    [
        (AbandonedJobError(), 1),
        (redis.exceptions.ConnectionError("Connection refused"), 2),
        (redis.exceptions.TimeoutError("Timeout reading from socket"), 2),
        (psycopg.OperationalError("the connection is lost"), 2),
        (_as_raised_by_sqlalchemy(psycopg.OperationalError("connection failed")), 2),
        (_as_raised_by_sqlalchemy(psycopg.errors.AdminShutdown("terminating")), 2),
        (_as_raised_by_sqlalchemy(psycopg.errors.DeadlockDetected("deadlock")), 2),
        # SQLAlchemy also calls this an OperationalError, but the same query most likely takes too long again.
        (_as_raised_by_sqlalchemy(psycopg.errors.QueryCanceled("timeout")), 0),
        (_as_raised_by_sqlalchemy(psycopg.errors.UniqueViolation("duplicate")), 0),
        # Python's own errors share their names with those of Redis, but may come from any outside API.
        (ConnectionError("weather API is down"), 0),
        (TimeoutError("weather API timed out"), 0),
        (redis.exceptions.ResponseError("wrong type"), 0),
        (JobTimeoutException("Task exceeded maximum timeout value"), 0),
        (ValueError("no data"), 0),
    ],
    ids=lambda value: (
        f"{type(value).__name__}: {value}"[:60]
        if isinstance(value, BaseException)
        else str(value)
    ),
)
def test_only_failures_of_the_platform_are_retried_in_any_case(error, max_retries):
    """The type and message that are recorded of an error are enough to tell whether the platform failed the job."""
    assert (
        max_retries_after_platform_failure(name_error_type(type(error)), str(error))
        == max_retries
    )


def test_a_killed_work_horse_is_not_blamed_on_the_platform():
    """RQ records a killed work-horse without a type, and its own job is the most likely reason that it was killed."""
    assert (
        max_retries_after_platform_failure(
            None, "Work-horse terminated unexpectedly; waitpid returned 9 (signal 9);"
        )
        == 0
    )
