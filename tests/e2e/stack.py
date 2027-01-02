"""A FlexMeasures host to test end to end, through the doors its users come in by.

Nothing is replaced here: the package is built and installed as in the Dockerfile,
its migrations create the database, gunicorn serves it, a worker process computes the jobs over a real Redis,
and the tests use HTTP and the installed ``flexmeasures`` command, reading the database itself only for what those do not show.

Settings, all required (the tests fail without them, rather than skip themselves):

- FM_E2E_ADMIN_DB_URI: a PostgreSQL server on which a database named ``fm_e2e_<pid>`` may be created and dropped.
- FM_E2E_REDIS: host:port:password:db of a local Redis, whose database with that number is emptied before the tests.
- FM_E2E_VENV: a directory to install the built package into.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import psycopg2
import redis

REPO = Path(__file__).resolve().parents[2]
OWNER = ("toy-user@flexmeasures.io", "toy-password")
COLLEAGUE = ("planner@toy-account.example.com", "colleague-Pass-8841")


def run(cmd, **kwargs):
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=300, **kwargs)
    assert (
        done.returncode == 0
    ), f"{cmd} failed:\n{done.stdout[-3000:]}\n{done.stderr[-3000:]}"
    return done.stdout


class Stack:
    """A FlexMeasures host: the installed package, its database, its server and its worker."""

    def __init__(self, home: Path):
        self.home = home
        self.new_venv = Path(os.environ["FM_E2E_VENV"])
        self.admin_uri = os.environ["FM_E2E_ADMIN_DB_URI"]
        self.db_name = f"fm_e2e_{os.getpid()}"
        redis_host, redis_port, redis_password, redis_db = os.environ[
            "FM_E2E_REDIS"
        ].split(":")
        # A released version is also served with these two files of the checkout, as installing it from PyPI does not bring them.
        # Should one of them start to use something that a release does not have yet, the release fails to start,
        # which is a problem of this test's setup, not of the upgrade.
        for name in ("wsgi.py", "gunicorn.conf.py"):
            shutil.copy(REPO / name, self.home / name)
        self.processes = []
        self.env = {
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "OMP_NUM_THREADS": "2",
            "FLEXMEASURES_ENV": "production",
            "SECRET_KEY": "e2e-secret-key-of-this-run-only",
            "SECURITY_TOTP_SECRETS": '{"1": "e2e-totp-secret-of-this-run-only"}',
            "SQLALCHEMY_DATABASE_URI": f"{self.admin_uri.rsplit('/', 1)[0]}/{self.db_name}",
            "FLEXMEASURES_REDIS_URL": redis_host,
            "FLEXMEASURES_REDIS_PORT": redis_port,
            "FLEXMEASURES_REDIS_PASSWORD": redis_password,
            "FLEXMEASURES_REDIS_DB_NR": redis_db,
        }

    def use(self, venv: Path):
        """Run the FlexMeasures that is installed in this environment from now on."""
        self.venv = venv
        self.env["PATH"] = f"{venv}/bin:/usr/bin:/bin"

    def install_release(self, version, as_of):
        """Install a released version from PyPI, with the dependencies that were out by the end of a date (in UTC), and use it.

        The date also applies to the release itself, so it cannot be before the day the release came out.
        """
        self.release = version
        venv = self.new_venv.with_name(f"{self.new_venv.name}-release-{version}")
        run(["uv", "venv", "-q", "--allow-existing", "--python", "3.12", str(venv)])
        run(
            f"uv pip install -q --exclude-newer {as_of}T23:59:59Z flexmeasures=={version} gunicorn==25.0.3".split(),
            cwd=self.home,
            env={**os.environ, "VIRTUAL_ENV": str(venv)},
        )
        self.use(venv)

    def install(self):
        """Build and install this checkout as the Dockerfile does, and use it."""
        self.use(self.new_venv)
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(self.venv)}
        env.pop("VIRTUAL_ENV", None)
        sync = ["uv", "sync", "--frozen", "--no-dev", "--no-editable", "--inexact"]
        run([*sync, "--reinstall-package", "flexmeasures"], cwd=REPO, env=env)
        run(
            ["uv", "pip", "install", "-q", "gunicorn==25.0.3"],
            cwd=self.home,
            env={**env, "VIRTUAL_ENV": str(self.venv)},
        )

    def empty_redis(self):
        """Start without the jobs of an earlier run.

        FlexMeasures answers a repeated schedule request with the job it already has in Redis,
        and each run's new database hands out the same sensor IDs.
        """
        host = self.env["FLEXMEASURES_REDIS_URL"]
        assert host in ("127.0.0.1", "localhost"), f"refusing to empty Redis on {host}"
        redis.Redis(
            host,
            int(self.env["FLEXMEASURES_REDIS_PORT"]),
            int(self.env["FLEXMEASURES_REDIS_DB_NR"]),
            self.env["FLEXMEASURES_REDIS_PASSWORD"],
        ).flushdb()

    def sql(self, uri, statement):
        """Execute a statement, and return the rows if it is a query."""
        connection = psycopg2.connect(uri)
        connection.autocommit = True
        try:
            cursor = connection.cursor()
            cursor.execute(statement)
            return cursor.fetchall() if cursor.description else None
        finally:
            connection.close()

    def cli(self, *args, **kwargs):
        return run(
            [f"{self.venv}/bin/flexmeasures", *args],
            cwd=self.home,
            env=self.env,
            **kwargs,
        )

    def start(self, name, *cmd):
        """Start a process, which logs to a file of its own per installed version, so that an upgrade keeps the logs of the release."""
        log_file = self.home / f"{name}-{self.venv.name}.log"
        with open(log_file, "w", encoding="utf-8") as log:
            process = subprocess.Popen(
                cmd, cwd=self.home, env=self.env, stdout=log, stderr=subprocess.STDOUT
            )
        self.processes.append(process)

    def logs(self, tail=3000):
        """The end of each log file: those of the server and the worker of each version, and the one FlexMeasures keeps itself."""
        return "\n".join(
            f"--- {f.name}\n{f.read_text()[-tail:]}"
            for f in sorted(self.home.glob("*.log"))
        )

    def request(self, method, path, token=None, body=None):
        """Return the status code and the parsed JSON of the response."""
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        if token:
            request.add_header("Authorization", token)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read() or "null")
        except urllib.error.HTTPError as error:
            text = error.read().decode()
            try:
                return error.code, json.loads(text)
            except ValueError:
                return error.code, text

    def wait_for(self, what, check, timeout=60):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                done, last = check()
            except OSError as error:
                done, last = False, error
            if done:
                return last
            stopped = [p.args for p in self.processes if p.poll() is not None]
            assert not stopped, f"{what}: {stopped} stopped\n{self.logs()}"
            time.sleep(0.3)
        raise AssertionError(
            f"{what}: not within {timeout} s. Last: {last}\n{self.logs()}"
        )

    def token(self, credentials):
        email, password = credentials
        status, body = self.request(
            "POST", "/api/requestAuthToken", body={"email": email, "password": password}
        )
        assert status == 200, body
        return body["auth_token"]

    def create_database(self):
        self.sql(self.admin_uri, f"CREATE DATABASE {self.db_name}")
        self.sql(
            self.env["SQLALCHEMY_DATABASE_URI"],
            (REPO / "ci/load-psql-extensions.sql").read_text(),
        )

    def drop_database(self):
        self.sql(self.admin_uri, f"DROP DATABASE IF EXISTS {self.db_name} WITH (FORCE)")

    def assert_migrated(self):
        """Check that the database is at the latest migration, by revision ID, as the output also holds log lines."""
        latest, current = (
            re.findall(r"^[0-9a-f]{12}\b", self.cli("db", command), re.M)
            for command in ("heads", "current")
        )
        assert len(latest) == 1 and current == latest, (latest, current)

    def add_toy_account(self):
        toy = self.cli("add", "toy-account", "--kind", "battery", "--shell-vars")
        self.ids = {
            key: int(value)
            for key, value in (
                line.split("=")
                for line in toy.splitlines()
                if line.startswith("FM_TOY_")
            )
        }

    def serve(self):
        """Start the server and a worker, and wait until the server answers."""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        gunicorn = f"--bind 127.0.0.1:{self.port} --workers 2 --threads 4 --preload --config gunicorn.conf.py"
        self.start(
            "server", f"{self.venv}/bin/gunicorn", *gunicorn.split(), "wsgi:application"
        )
        self.start(
            "worker",
            f"{self.venv}/bin/flexmeasures",
            *"jobs run-worker --name e2e --queue scheduling|ingestion|reporting".split(),
        )
        self.wait_for(
            "the server answers",
            lambda: (lambda r: (r[0] == 200, r))(self.request("GET", "/api/ops/ping")),
        )

    def stop(self):
        for process in self.processes:
            process.terminate()
        for process in self.processes:
            try:
                process.wait(20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        self.processes = []
