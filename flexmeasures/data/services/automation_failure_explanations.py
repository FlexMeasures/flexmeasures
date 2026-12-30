"""Explain failed automation runs to the users of an organisation, as far as there is something they can do about them.

An error of a run is written for whoever runs the server.
A user can act on some of them, such as missing data, once they are told in plain words what is wrong and what to do.
All other errors, such as those of the database or of a lost worker, are up to the host, so they are not explained here.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from flexmeasures.data.models.automations import AutomationRun


@dataclass(frozen=True)
class FailureExplanation:
    """What is wrong, and what a user can do about it, each in plain sentences."""

    problem: str
    advice: str


# How forecasting pipelines name the sensor that misses data, and say how much of it is missing.
MISSING_VALUES_PATTERN = re.compile(
    r"Sensor (?P<name>.+) \(ID: (?P<id>\d+)\)\S* has (?P<missing>[\d.]+)% missing values"
    r" which exceeds the allowed threshold of (?P<allowed>[\d.]+)%"
)
PRICE_SENSOR_PATTERN = re.compile(r"\(sensor (?P<id>\d+)\)")
# An HTTP exception, such as a refusal, starts its message with its status.
HTTP_STATUS_PATTERN = re.compile(r"^\d{3} [\w ]+: ")


def _explain_missing_data(message: str) -> FailureExplanation:
    missing_values = MISSING_VALUES_PATTERN.search(message)
    if missing_values:
        return FailureExplanation(
            problem="Sensor {id} ('{name}') misses {missing}% of the values this needs, while at most {allowed}% may be missing.".format(
                **missing_values.groupdict()
            ),
            advice="Check whether that sensor still receives data, for instance whether the device that sends it is online.",
        )
    return FailureExplanation(
        problem="There is not enough historical data to forecast this far ahead.",
        advice="Upload more historical data, or forecast a shorter period.",
    )


def _explain_missing_prices(message: str) -> FailureExplanation:
    sensor = PRICE_SENSOR_PATTERN.search(message)
    prices = f"on sensor {sensor['id']} " if sensor else ""
    return FailureExplanation(
        problem=f"There are no prices {prices}for the period to plan.",
        advice="Check whether the prices still come in, and whether they come in before this automation runs.",
    )


def _explain_infeasible_schedule(message: str) -> FailureExplanation:
    return FailureExplanation(
        problem="No schedule can meet all the limits that are set for the devices and the site.",
        advice="Check these limits, for instance whether a state of charge is asked for that cannot be reached in time.",
    )


def _explain_refused_access(message: str) -> FailureExplanation:
    return FailureExplanation(
        problem=HTTP_STATUS_PATTERN.sub("", message),
        advice="Give that user access again, or let the automation run as another user, by editing it on its Automations page.",
    )


# By the type of error that a run records. Leave out an error that a user can do nothing about, or that has other causes, too.
EXPLANATIONS: dict[str, Callable[[str], FailureExplanation]] = {
    "NotEnoughDataException": _explain_missing_data,
    "UnknownPricesException": _explain_missing_prices,
    "InfeasibleProblemException": _explain_infeasible_schedule,
    "RunsRefused": _explain_refused_access,
}


def explain_failure(run: AutomationRun) -> FailureExplanation | None:
    """Explain to a user why this run failed, or return None if there is nothing we know they can do about it."""
    explain = EXPLANATIONS.get(run.last_error_type or "")
    if explain is None:
        return None
    return explain(run.last_error_message or "")
