from __future__ import annotations

import math

from sqlalchemy import select, event
from fakeredis import FakeStrictRedis

from flexmeasures.data.models.time_series import Sensor


def math_sqrt_error_message() -> str:
    """The message of the ``ValueError`` that ``math.sqrt(-1)`` raises, on the running Python.

    Tests fail a job with ``math.sqrt(-1)`` and check the message it stores.
    Python 3.14 reworded that message from "math domain error" to "expected a nonnegative input, got -1.0",
    so tests ask the running Python for it rather than spell it out.
    """
    try:
        math.sqrt(-1)
    except ValueError as exc:
        return str(exc)
    raise AssertionError("math.sqrt(-1) did not raise a ValueError")


def get_test_sensor(db) -> Sensor | None:
    sensor = db.session.execute(
        select(Sensor).filter_by(name="epex_da")
    ).scalar_one_or_none()
    return sensor


def get_power_sensor(asset) -> Sensor:
    """Get the sensor named "power" of an asset, so that a test does not depend on its position in `asset.sensors`."""
    return next(sensor for sensor in asset.sensors if sensor.name == "power")


class QueryCounter(object):
    """Context manager to count SQLALchemy queries."""

    def __init__(self, connection):
        self.connection = connection.engine
        self.count = 0

    def __enter__(self):
        event.listen(self.connection, "before_cursor_execute", self.callback)
        return self

    def __exit__(self, *args, **kwargs):
        event.remove(self.connection, "before_cursor_execute", self.callback)

    def callback(self, *args, **kwargs):
        self.count += 1


class RQCompatibleFakeStrictRedis(FakeStrictRedis):
    """
    A fake Redis client that is compatible with RQ >= 2.9.0.
    """

    def client_list(self, *args, **kwargs):
        clients = super().client_list(*args, **kwargs)
        for client in clients:
            client.setdefault("addr", "fakeredis:0")
        return clients
