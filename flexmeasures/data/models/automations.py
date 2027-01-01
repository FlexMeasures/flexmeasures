"""Automations: recurring tasks defined per asset."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import current_app
from pytz import all_timezones_set
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.mutable import MutableDict, MutableList
from sqlalchemy.orm import validates

from flexmeasures.auth.policy import AuthModelMixin
from flexmeasures.data import db
from flexmeasures.utils.time_utils import server_now


def get_default_automation_timezone(asset=None) -> str:
    """Return the timezone to snapshot when an automation is created.

    An automation recurs in the timezone of whatever it automates, so the asset's own timezone is the better guess,
    and the server's setting only says where the server is.
    The asset's is read the way `GenericAsset.timezone` reads it, from its attribute or else from one of its sensors,
    except that the fallback is the server setting rather than UTC.
    """
    if asset is not None:
        asset_timezone = None
        if asset.has_attribute("timezone"):
            asset_timezone = asset.get_attribute("timezone")
        elif asset.sensors:
            asset_timezone = asset.sensors[0].timezone
        if asset_timezone in all_timezones_set:
            return asset_timezone
    timezone_name = current_app.config.get("FLEXMEASURES_TIMEZONE", "UTC")
    if timezone_name not in all_timezones_set:
        raise ValueError(f"Timezone '{timezone_name}' does not exist.")
    return timezone_name


def get_initial_cursor() -> datetime:
    """Return a cursor which keeps the automation's creation minute eligible."""
    return get_revision_start() - timedelta(minutes=1)


def get_revision_start() -> datetime:
    """Return the minute an automation's recurrence starts from, when it is created or reset, which is the current minute."""
    return server_now().astimezone(timezone.utc).replace(second=0, microsecond=0)


class Automation(db.Model, AuthModelMixin):
    """A recurring task on an asset, such as computing forecasts.

    The recurrence is defined by a cron string.
    Every automation has a data generator, linked through a data source:
    a forecaster and its configuration for a forecast automation,
    a scheduler and the flex config it computes under for a schedule automation,
    and a reporter and its configuration for a report automation.
    A forecast automation's generator is chosen when it is created, and so is a report automation's.
    A schedule automation's is assembled from the trigger message and what its asset stores,
    so the runner puts it together afresh on every run.
    """

    __tablename__ = "automation"
    __table_args__ = (
        db.CheckConstraint(
            "max_dispatch_attempts IS NULL OR max_dispatch_attempts >= 1",
            name="automation_max_dispatch_attempts_ck",
        ),
        db.CheckConstraint(
            "max_job_retries >= 0", name="automation_max_job_retries_ck"
        ),
    )

    SUPPORTED_TYPES = ["forecasting", "scheduling", "reporting"]

    # What one result of each type is called, for messages that talk about a single result,
    # such as the parameters an automation of that type computes with.
    RESULT_NOUNS = {
        "forecasting": "forecast",
        "scheduling": "schedule",
        "reporting": "report",
    }

    id = db.Column(db.Integer, autoincrement=True, primary_key=True)
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=server_now
    )
    asset_id = db.Column(
        db.Integer,
        db.ForeignKey("generic_asset.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    type = db.Column(db.String(80), nullable=False, default="forecasting")
    name = db.Column(db.String(80), nullable=False)
    cronstr = db.Column(db.String(80), nullable=False)
    timezone = db.Column(
        db.String(64), nullable=False, default=get_default_automation_timezone
    )
    # The scheduled time of the most recent run this automation committed to.
    # Runs at or before it are never queued again, which is what makes catch-up after downtime queue only the latest missed run.
    # It advances just before queueing, so it records that a run was claimed, not that queueing or the forecast itself succeeded.
    cursor = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=get_initial_cursor,
    )
    revision = db.Column(db.Integer, nullable=False, default=1)
    # The first minute the current revision of the recurrence is due in, set on creation and on each reset (see `update_automation`).
    # A time before it was not due by this recurrence, so a run waiting for this automation at that time goes ahead without it.
    revision_started_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=get_revision_start,
    )
    active = db.Column(db.Boolean, nullable=False, default=True)
    # Whether this automation is critical to the organisation running FlexMeasures.
    # It changes nothing about how the automation runs or how its failures are retried;
    # it only decides whether a failure is handed to the critical-failure hooks (see `flexmeasures.data.services.automation_failure_hooks`),
    # where a host's own business logic can act on it, for instance by paging the engineer on duty.
    critical = db.Column(db.Boolean, nullable=False, default=False)
    # Whether `flexmeasures monitor automations` reports this automation's failed runs.
    monitored = db.Column(
        db.Boolean, nullable=False, default=True, server_default="true"
    )
    # When monitoring was last switched back on, which tells the digest which runs failed while it was off.
    monitoring_resumed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    # How a run of this automation is retried, as far as its type allows (see `types_retrying_dispatch` and `retries_failed_jobs`).
    # A dispatch is retried when queueing the run's jobs fails; null keeps the defaults of `AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS` and of `_retry_delay`, which waits longer after each attempt.
    max_dispatch_attempts = db.Column(db.Integer, nullable=True)
    dispatch_retry_delay = db.Column(db.Interval, nullable=True)
    # A job is retried when a worker ran it and it failed; by default only if the platform failed it (see `max_retries_after_platform_failure`), and a set delay is waited before each retry.
    max_job_retries = db.Column(
        db.Integer, nullable=False, default=0, server_default="0"
    )
    job_retry_delay = db.Column(db.Interval, nullable=True)
    # Whether the automation's runs can start and work: "ok", "runs-refused" or "runs-failing" (with a reason and a message),
    # or "unknown" until first checked.
    # It is stored rather than worked out on every read, so that listing automations stays cheap,
    # and kept up to date after each run and whenever something it depends on changes (see `flexmeasures.data.services.automation_status`).
    status = db.Column(
        db.String(32), nullable=False, default="unknown", server_default="unknown"
    )
    status_reason = db.Column(db.String(64), nullable=True)
    status_message = db.Column(db.Text, nullable=True)
    # When the status last changed, which says since when an automation's runs have been refused.
    status_changed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    generator_id = db.Column(
        db.Integer, db.ForeignKey("data_source.id"), nullable=False
    )
    # No FK: deleting the creator must preserve the identity and fail closed at run time.
    # Null means trusted CLI creation, including automations predating this field.
    execution_user_id = db.Column(db.Integer, nullable=True)
    parameters = db.Column(MutableDict.as_mutable(JSONB), nullable=False, default={})

    asset = db.relationship(
        "GenericAsset",
        foreign_keys=[asset_id],
        backref=db.backref(
            "automations",
            lazy=True,
            cascade="all, delete-orphan",
            passive_deletes=True,
            order_by="Automation.id",
        ),
    )
    generator = db.relationship("DataSource", foreign_keys=[generator_id])
    runs = db.relationship(
        "AutomationRun",
        back_populates="automation",
        lazy=True,
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="desc(AutomationRun.scheduled_at)",
    )
    # The automations whose latest run due at or before its own scheduled time each run of this one waits for (see `AutomationDependency`).
    dependencies = db.relationship(
        "AutomationDependency",
        foreign_keys="AutomationDependency.automation_id",
        back_populates="automation",
        lazy=True,
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="AutomationDependency.upstream_id",
    )

    @validates("timezone")
    def validate_timezone(self, key: str, timezone: str) -> str:
        """Require an exact timezone name from the IANA timezone database."""
        if timezone not in all_timezones_set:
            raise ValueError(f"Timezone '{timezone}' does not exist.")
        return timezone

    def __acl__(self):
        """
        Whoever can read the asset can read its automations.
        Updating and deleting automations is allowed for whoever may add data under the asset,
        which is what defining an automation amounts to.
        """
        if self.asset is None:
            return {}
        asset_acl = self.asset.__acl__()
        return {
            "read": asset_acl["read"],
            "manage-automations": asset_acl["manage-automations"],
            # Compatibility for callers still checking broad CRUD permissions.
            "update": asset_acl["manage-automations"],
            "delete": asset_acl["manage-automations"],
        }

    def __repr__(self):
        return "<Automation %s: %r (%s on asset %s, %s)>" % (
            self.id,
            self.name,
            self.type,
            self.asset_id,
            "active" if self.active else "inactive",
        )

    @property
    def next_run(self) -> datetime | None:
        """The next scheduled clock time, excluding any pending catch-up run."""
        from flexmeasures.data.services.automations import get_next_scheduled_run

        return get_next_scheduled_run(self, server_now())

    @property
    def input_sensors(self) -> list:
        """The sensors that this automation reads data from on each run, as far as they can be worked out.

        Reports no sensors if they cannot be, so do not use this to decide whether something is permitted;
        see `resolve_automation_sensors` for that.
        """
        from flexmeasures.data.services.automations import get_automation_sensors

        return get_automation_sensors(self)["input_sensors"]

    @property
    def output_sensors(self) -> list:
        """The sensors that this automation writes data to on each run. See `input_sensors`."""
        from flexmeasures.data.services.automations import get_automation_sensors

        return get_automation_sensors(self)["output_sensors"]


class AutomationMonitoring(db.Model):
    """A user's explicit choice about the automations of an account.

    When `flexmeasures monitor automations` reports failed runs, each user whose choice says so
    receives a digest of the failed automations on the account's assets (that they may read).

    A row stores an explicit choice (`subscribed`); without a row, the role decides:
    account admins are subscribed to their own account and consultants to each client account of theirs.
    """

    __tablename__ = "automation_monitoring"
    __table_args__ = (
        db.UniqueConstraint(
            "user_id", "account_id", name="automation_monitoring_user_id_account_id_key"
        ),
    )

    id = db.Column(db.Integer, autoincrement=True, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("fm_user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    account_id = db.Column(
        db.Integer,
        db.ForeignKey("account.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    subscribed = db.Column(db.Boolean, nullable=False, default=True)

    user = db.relationship(
        "User",
        backref=db.backref(
            "automation_monitorings",
            lazy="dynamic",
            cascade="all, delete-orphan",
            order_by="AutomationMonitoring.id",
        ),
    )
    account = db.relationship(
        "Account",
        backref=db.backref(
            "automation_monitorings",
            lazy="dynamic",
            cascade="all, delete-orphan",
            order_by="AutomationMonitoring.id",
        ),
    )

    def __repr__(self):
        return "<AutomationMonitoring: user %s monitors account %s>" % (
            self.user_id,
            self.account_id,
        )


class AutomationDependency(db.Model):
    """One automation that another automation's runs wait for.

    A run of the dependent automation is dispatched only once the upstream automation's latest run due at or before its own scheduled time has ended,
    and is skipped if that run failed, unless the dependency allows for failure.
    """

    __tablename__ = "automation_dependency"

    automation_id = db.Column(
        db.Integer,
        db.ForeignKey("automation.id", ondelete="CASCADE"),
        primary_key=True,
    )
    upstream_id = db.Column(
        db.Integer,
        db.ForeignKey("automation.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    # Whether the dependent run goes ahead when the upstream run failed, rather than being skipped.
    allow_failure = db.Column(db.Boolean, nullable=False, default=False)

    automation = db.relationship(
        "Automation", foreign_keys=[automation_id], back_populates="dependencies"
    )
    upstream = db.relationship("Automation", foreign_keys=[upstream_id])

    def __repr__(self):
        return "<AutomationDependency: automation %s waits for automation %s%s>" % (
            self.automation_id,
            self.upstream_id,
            ", also when it fails" if self.allow_failure else "",
        )


# A job intent counts as dispatched from this status onwards: it is in Redis, whatever became of it since.
AUTOMATION_RUN_JOB_QUEUED_OR_LATER = (
    "queued",
    "running",
    "succeeded",
    "failed",
    "canceled",
)


class AutomationRun(db.Model):
    """Durable execution record for one run of an automation, scheduled or on demand."""

    __tablename__ = "automation_run"
    __table_args__ = (
        # One run per scheduled occurrence, while on-demand runs can share a time with any other run.
        db.Index(
            "automation_run_occurrence_uq",
            "automation_id",
            "scheduled_at",
            "revision",
            unique=True,
            postgresql_where=db.text("trigger = 'schedule'"),
        ),
        db.CheckConstraint(
            "trigger IN ('schedule', 'on-demand')",
            name="automation_run_trigger_ck",
        ),
        db.CheckConstraint(
            "dispatch_state IN ('pending', 'claimed', 'waiting', 'partially_queued', 'queued', 'failed')",
            name="automation_run_dispatch_state_ck",
        ),
        db.CheckConstraint(
            "execution_state IN ('pending', 'running', 'succeeded', 'failed', 'canceled', 'skipped')",
            name="automation_run_execution_state_ck",
        ),
    )

    id = db.Column(db.Integer, autoincrement=True, primary_key=True)
    automation_id = db.Column(
        db.Integer,
        db.ForeignKey("automation.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=server_now
    )
    updated_at = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=server_now,
        onupdate=server_now,
    )
    scheduled_at = db.Column(db.DateTime(timezone=True), nullable=False)
    revision = db.Column(db.Integer, nullable=False)
    # Whether the run was due by the automation's schedule, or asked for on demand along with a chain of runs (see `run_automation_chain`).
    trigger = db.Column(db.String(16), nullable=False, default="schedule")
    automation_type = db.Column(db.String(80), nullable=False)
    generator_id = db.Column(db.Integer, nullable=True)
    # A run that is 'waiting' holds back its jobs until the upstream runs it depends on have ended (see `AutomationDependency`).
    dispatch_state = db.Column(db.String(32), nullable=False, default="pending")
    # A run that is 'skipped' queued no jobs, because an upstream run it depends on did not succeed.
    execution_state = db.Column(db.String(32), nullable=False, default="pending")
    claim_owner = db.Column(db.String(128), nullable=True)
    claimed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    claim_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    attempt_count = db.Column(db.Integer, nullable=False, default=0)
    first_enqueued_at = db.Column(db.DateTime(timezone=True), nullable=True)
    dispatch_completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    execution_started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    execution_completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error_type = db.Column(db.String(160), nullable=True)
    last_error_message = db.Column(db.Text, nullable=True)
    # When the critical-failure hooks were told about this run, so that one run pages once,
    # however many of its jobs fail and however often its dispatch is retried.
    critical_failure_notified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    # When `flexmeasures monitor automations` reported this run as failed or stuck, so that it is reported once.
    alerted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    parameters = db.Column(MutableDict.as_mutable(JSONB), nullable=False, default=dict)
    plan = db.Column(MutableDict.as_mutable(JSONB), nullable=False, default=dict)

    automation = db.relationship("Automation", back_populates="runs")
    attempts = db.relationship(
        "AutomationRunAttempt",
        back_populates="run",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="AutomationRunAttempt.attempt_no",
    )
    job_intents = db.relationship(
        "AutomationRunJob",
        back_populates="run",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="AutomationRunJob.logical_job_key",
    )

    @validates(
        "scheduled_at",
        "created_at",
        "updated_at",
        "claimed_at",
        "claim_expires_at",
        "first_enqueued_at",
        "dispatch_completed_at",
        "execution_started_at",
        "execution_completed_at",
        "critical_failure_notified_at",
        "alerted_at",
    )
    def validate_datetime_is_aware(
        self, key: str, value: datetime | None
    ) -> datetime | None:
        """Store all automation run timestamps as timezone-aware UTC datetimes."""
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"Automation run {key} must be timezone-aware.")
        return value.astimezone(timezone.utc)

    @property
    def intended_job_count(self) -> int:
        """Return the number of persisted logical job intents."""
        return len(self.job_intents)

    @property
    def queued_job_count(self) -> int:
        """Return the number of logical jobs durably marked as queued or later."""
        return sum(
            1
            for intent in self.job_intents
            if intent.status in AUTOMATION_RUN_JOB_QUEUED_OR_LATER
        )


class AutomationRunAttempt(db.Model):
    """One durable attempt to claim and dispatch an automation run."""

    __tablename__ = "automation_run_attempt"
    __table_args__ = (
        db.UniqueConstraint(
            "run_id", "attempt_no", name="automation_run_attempt_no_uq"
        ),
    )

    id = db.Column(db.Integer, autoincrement=True, primary_key=True)
    run_id = db.Column(
        db.Integer,
        db.ForeignKey("automation_run.id", ondelete="CASCADE"),
        nullable=False,
    )
    attempt_no = db.Column(db.Integer, nullable=False)
    owner = db.Column(db.String(128), nullable=False)
    started_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=server_now
    )
    finished_at = db.Column(db.DateTime(timezone=True), nullable=True)
    outcome = db.Column(db.String(64), nullable=True)
    queued_job_count = db.Column(db.Integer, nullable=False, default=0)
    error_type = db.Column(db.String(160), nullable=True)
    error_message = db.Column(db.Text, nullable=True)

    run = db.relationship("AutomationRun", back_populates="attempts")

    @validates("started_at", "finished_at")
    def validate_datetime_is_aware(
        self, key: str, value: datetime | None
    ) -> datetime | None:
        """Store all automation run attempt timestamps as timezone-aware UTC datetimes."""
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"Automation run attempt {key} must be timezone-aware.")
        return value.astimezone(timezone.utc)


class AutomationRunJob(db.Model):
    """Durable outbox record for one logical job in an automation run."""

    __tablename__ = "automation_run_job"
    __table_args__ = (
        db.UniqueConstraint(
            "run_id", "logical_job_key", name="automation_run_job_logical_uq"
        ),
        db.UniqueConstraint("rq_job_id", name="automation_run_job_rq_job_uq"),
        db.CheckConstraint(
            "status IN ('pending', 'queued', 'running', 'succeeded', 'failed', 'canceled')",
            name="automation_run_job_status_ck",
        ),
    )

    id = db.Column(db.Integer, autoincrement=True, primary_key=True)
    run_id = db.Column(
        db.Integer,
        db.ForeignKey("automation_run.id", ondelete="CASCADE"),
        nullable=False,
    )
    logical_job_key = db.Column(db.String(128), nullable=False)
    rq_job_id = db.Column(db.String(191), nullable=False)
    queue = db.Column(db.String(80), nullable=False, default="forecasting")
    kind = db.Column(db.String(80), nullable=False)
    status = db.Column(db.String(32), nullable=False, default="pending")
    enqueued_at = db.Column(db.DateTime(timezone=True), nullable=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    finished_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error_type = db.Column(db.String(160), nullable=True)
    last_error_message = db.Column(db.Text, nullable=True)
    depends_on = db.Column(MutableList.as_mutable(JSONB), nullable=False, default=list)
    payload = db.Column(MutableDict.as_mutable(JSONB), nullable=False, default=dict)
    # How often this job was queued again after it failed (see `retry_failed_automation_jobs`).
    retry_count = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    # When a failed job is next queued again, which is only set while its run is still retried.
    retry_due_at = db.Column(db.DateTime(timezone=True), nullable=True)

    run = db.relationship("AutomationRun", back_populates="job_intents")

    @validates("enqueued_at", "started_at", "finished_at", "retry_due_at")
    def validate_datetime_is_aware(
        self, key: str, value: datetime | None
    ) -> datetime | None:
        """Store all automation run job timestamps as timezone-aware UTC datetimes."""
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"Automation run job {key} must be timezone-aware.")
        return value.astimezone(timezone.utc)
