"""Logic for queueing and running reporting jobs."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from flask import current_app
from marshmallow import Schema, ValidationError
from rq import get_current_job
from rq.job import Job

from flexmeasures.data import db
from flexmeasures.data.schemas.reporting import ReporterParametersSchema
from flexmeasures.data.services.automations import record_outcome_on_automation_run
from flexmeasures.data.services.generator_results import (
    check_generator_results,
    describe_generator,
    is_annotation_result,
    outputs_of_job_result,
    result_content,
    save_generator_results,
)

if TYPE_CHECKING:
    from flexmeasures.data.models.reporting import Reporter


def create_reporting_job(reporter: "Reporter", queue: str = "reporting") -> Job:
    """Queue a job that computes a report and stores its results.

    A reporter that records annotations on sensors (its `annotated_sensors`) may name no output sensors,
    in which case the job is listed under the sensors it annotates.
    """
    parameters = reporter._parameters_schema.dump(reporter._parameters)
    # A reporter that records annotations on sensors (its `annotated_sensors`) may name no output sensors:
    # the job is then listed under the sensors it annotates, so the output is then not required.
    annotated_sensor_ids = [
        sensor.id for sensor in getattr(reporter, "annotated_sensors", [])
    ]
    checked_fields = (
        ("input", "output")
        if parameters.get("output") or not annotated_sensor_ids
        else ("input",)
    )
    # Validate the dataflow with the reporter's own input and output fields, which may relax the base schema's
    # (a reporter that finds its own input, say), and with the base schema's fields where the reporter's schema has none.
    # Only the fields are taken over, not the schema's own validators, which may need other parameters, such as start.
    own_fields = getattr(reporter._parameters_schema, "fields", {})
    base_fields = ReporterParametersSchema().fields
    Schema.from_dict(
        {
            name: deepcopy(own_fields.get(name, base_fields[name]))
            for name in checked_fields
        }
    )().load(
        {field: parameters[field] for field in checked_fields if field in parameters}
    )
    # A reporter's own schema may leave the output out, when the reporter can find it elsewhere (the AggregatorReporter, from its device group, say).
    # So ask the reporter which sensors it records on, and refuse a report that records nowhere, before anything is stored or queued.
    output_sensor_ids = [sensor.id for sensor in reporter.output_sensors]
    output_sensor_ids += [
        sensor_id
        for sensor_id in annotated_sensor_ids
        if sensor_id not in output_sensor_ids
    ]
    if not output_sensor_ids:
        raise ValidationError(
            {
                "output": [
                    "The report has no sensor to record on: name one in the output parameters."
                ]
            }
        )
    # Likewise, a reporter's own schema may leave the input out (the AggregatorReporter, which can read a device group instead),
    # so refuse a report that reads from nowhere, rather than queue a job that can only fail in the worker.
    if not parameters.get("input") and not reporter.input_sensors:
        raise ValidationError(
            {
                "input": [
                    "The report has no sensor to read from: name one in the input parameters."
                ]
            }
        )

    # The reporting worker runs in a separate process, so the data source has to be committed before the job is enqueued.
    # Note that reporter.data_source may have only just created it, and that our views do not auto-commit.
    reporter._data_source = db.session.merge(reporter.data_source)
    db.session.commit()
    data_source_id = reporter._data_source.id

    job_metadata = {
        "data_source_info": {"id": data_source_id},
        "start": parameters.get("start"),
        "end": parameters.get("end"),
        "sensor_id": output_sensor_ids[0],
    }
    if reporter._job_trigger:
        job_metadata["trigger"] = reporter._job_trigger

    job = Job.create(
        run_report_job,
        kwargs={"data_source_id": data_source_id, "parameters": parameters},
        connection=current_app.queues[queue].connection,
        ttl=int(
            current_app.config.get(
                "FLEXMEASURES_JOB_TTL", timedelta(-1)
            ).total_seconds()
        ),
        result_ttl=int(
            current_app.config.get(
                "FLEXMEASURES_PLANNING_TTL", timedelta(-1)
            ).total_seconds()
        ),
        meta=job_metadata,
    )
    current_app.queues[queue].enqueue_job(job)
    for sensor_id in output_sensor_ids:
        current_app.job_map.add(
            sensor_id,
            job_id=job.id,
            queue=queue,
            asset_or_sensor_type="sensor",
        )
    return job


def count_persistable_values(data) -> int:
    """Count computed values that will not be dropped as NaN before persistence.

    This does not account for valid values that ``save_to_db`` may skip because
    they are unchanged.
    A list of findings (from a result of annotations) counts its findings.
    """
    from timely_beliefs import BeliefsSeries

    if isinstance(data, list):
        return len(data)

    if isinstance(data, BeliefsSeries):
        return int(data.notna().sum())
    return len(data.dropna(subset=["event_value"]))


def compute_report(
    reporter: "Reporter",
    parameters: dict,
    permitted_output_sensor_ids: set[int] | None = None,
    automation_id: int | None = None,
) -> list[dict]:
    """Compute a report, and refuse it if it would record on a sensor outside the permitted ones.

    The outputs are judged before they are handed back, so that no caller receives results for unchecked sensors,
    also one that only shows them, as a dry run does.

    :param reporter: the reporter computing the report.
    :param parameters: the reporter parameters to compute with.
    :param permitted_output_sensor_ids: if given, every computed result must record on one of these sensors,
        or a GeneratorWritesUncheckedSensor error is raised.
        Pass None where no such check applies (e.g. the CLI).
    :param automation_id: named in the GeneratorWritesUncheckedSensor error, if raised.
    """
    results = reporter.compute(parameters=parameters)
    check_generator_results(
        results,
        permitted_output_sensor_ids,
        describe_generator(reporter),
        automation_id,
    )
    return results


def compute_and_save_report(
    reporter: "Reporter",
    parameters: dict,
    permitted_output_sensor_ids: set[int] | None = None,
    automation_id: int | None = None,
) -> tuple[list[dict], list[dict]]:
    """Compute a report, check it as `compute_report` does, and save it, as the synchronous CLI and the background worker both do.

    It is saved the way every data generator's results are, by `save_generator_results`:
    within a savepoint, so a report that fails halfway leaves none of its results staged,
    and without committing, which is left to the caller.

    :returns: the computed results, and per result a summary of what was saved:
        the sensor id, the number of beliefs computed ("n_computed"), which counts every belief the report returned,
        and the number of beliefs saved ("n_rows"), which leaves out NaN values and beliefs that were already on record.
    """
    results = compute_report(
        reporter, parameters, permitted_output_sensor_ids, automation_id
    )
    return results, save_generator_results(results)


def recheck_access_of_triggering_user(
    rq_job: Job | None, reporter: "Reporter", parameters: dict
) -> None:
    """Check the access of the user who triggered a report job, against the sensors the report resolves now.

    A report can resolve its sensors differently in the worker than it did when it was triggered:
    for example, the AggregatorReporter reads the members of a device group from the flex-config again.
    So the user's access is checked again, before anything is computed.
    Jobs not triggered by a user (CLI, automations, which check their own execution user) are not affected.
    """
    from flexmeasures.data.models.user import User
    from flexmeasures.data.services.data_generators import (
        check_sensor_access_of_user,
        resolve_data_generator_sensors,
    )

    trigger = (rq_job.meta.get("trigger") if rq_job is not None else None) or {}
    user_id = trigger.get("user_id")
    if user_id is None:
        return
    user = db.session.get(User, user_id, populate_existing=True)
    sensors = resolve_data_generator_sensors(
        reporter, reporter._parameters_schema.load(parameters)
    )
    check_sensor_access_of_user(
        user, sensors["input_sensors"], sensors["output_sensors"]
    )


@record_outcome_on_automation_run
def run_report_job(data_source_id: int, parameters: dict) -> dict:
    """Compute and store a report in a reporting worker.

    The job's result lists, under "outputs", one entry per output sensor:
    the sensor (by ID), the number of beliefs computed ("num-computed-beliefs") and the number of beliefs recorded ("num-recorded-beliefs").

    If the report was triggered by an automation, the end of the report window is recorded upon success,
    so the automation's next default window starts where this one ended.
    A failed report job therefore leaves no permanent gap in the reported periods.
    """
    from flexmeasures.data.models.data_sources import DataSource
    from flexmeasures.data.models.reporting import Reporter

    source = db.session.get(DataSource, data_source_id)
    if source is None:
        raise ValueError(f"Data source {data_source_id} no longer exists.")
    reporter = source.data_generator
    if not isinstance(reporter, Reporter):
        raise ValueError(f"Data source {data_source_id} does not store a Reporter.")
    reporter._parameters = None

    # An automation's job may only record on the sensors its creator was checked against.
    # Judge the whole set before writing any of it.
    from flexmeasures.data.services.automations import (
        automation_id_of_job,
        sensors_automation_job_may_record_on,
    )

    rq_job = get_current_job()
    recheck_access_of_triggering_user(rq_job, reporter, parameters)
    permitted_output_sensor_ids = sensors_automation_job_may_record_on(rq_job)
    automation_id = automation_id_of_job(rq_job)
    results, saved = compute_and_save_report(
        reporter,
        parameters,
        permitted_output_sensor_ids=permitted_output_sensor_ids,
        automation_id=automation_id,
    )
    db.session.commit()

    log_report_outcome(source, results, saved)

    # The job's trigger says whether an automation created it, as it does for the guard above.
    # An automation deleted since the job was queued has no permitted set, and no next run to continue from.
    if (
        automation_id is not None
        and permitted_output_sensor_ids is not None
        and parameters.get("end")
    ):
        from flexmeasures.data.services.automations import record_automation_run

        record_automation_run(
            automation_id, now=datetime.fromisoformat(parameters["end"])
        )

    return {"outputs": outputs_of_job_result(saved)}


def log_report_outcome(source, results: list[dict], saved: list[dict]) -> None:
    """Log what a report job computed and recorded.

    A report of findings (results of the kind "annotations") that finds nothing ran as it should, so that is no warning.
    """
    if results and all(is_annotation_result(result) for result in results):
        summary = ", ".join(
            f"sensor {result['sensor_id']}: {result['n_computed']} finding(s), {result['n_rows']} version(s) recorded"
            for result in saved
        )
        current_app.logger.info(
            "Report by %s ran successfully, recording the findings that were new or changed (%s).",
            source,
            summary,
        )
        return
    # Say both counts, as saving none of what was computed is not the same as computing nothing.
    summary = ", ".join(
        f"sensor {result['sensor_id']}: computed {result['n_computed']}, recorded {result['n_rows']}"
        for result in saved
    )
    if any(result["n_rows"] for result in saved):
        current_app.logger.info(
            "Report by %s ran successfully, recording the values that were not yet on record (%s).",
            source,
            summary,
        )
    elif any(count_persistable_values(result_content(result)) for result in results):
        # Saving nothing is not the same as computing nothing: the values it computed were on record already, or NaN.
        current_app.logger.info(
            "Report by %s ran successfully, but recorded nothing new, as every value it computed was already on record or had no value (%s).",
            source,
            summary,
        )
    else:
        current_app.logger.warning(
            "Report by %s produced no persistable values (%s). This can happen when its inputs do not align on source and belief time.",
            source,
            summary,
        )
