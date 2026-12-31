"""One hosted qualification run; raw output stays on the disposable runner.

Only --self-check is permitted locally. Public evidence is rebuilt from numeric
fields: pytest output, exception messages, SQL and audit records are never copied.
"""

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

from b010_session_diagnostics import validate_record, self_check as diagnostic_self_check


BRANCH = "refs/heads/qualification/b010-linux"
REPOSITORY = "KrushnakantKulkarni/Foreman-Ai"
CI_BRANCHES = frozenset(("main", "testing"))
LOCK_SHA256 = "91782689d66d6163d5deb0ac207c891198d671624f3ec172aab1b8ba066d4ddc"
GIB = 1024 ** 3
MOUNTS = ("app", "tests", "alembic", "scripts", "pyproject.toml", "uv.lock", "alembic.ini")
IMAGES = ("python:3.12-slim", "pgvector/pgvector:pg16", "redis:7.4-alpine")
PREPARATION_STEPS = frozenset((
    "Read Docker storage root", "Measure Docker filesystem capacity", "Read Docker memory capacity",
    "Verify source commit", "Pull Python image", "Pull PostgreSQL image", "Pull Redis image",
    "Build locked Python environment", "Inspect Python image", "Inspect PostgreSQL image",
    "Inspect Redis image", "Inspect locked Python image", "Check qualification volume name",
    "Create qualification volume", "Check PostgreSQL container name", "Create PostgreSQL container",
    "Start PostgreSQL container", "Check Redis container name", "Create Redis container", "Start Redis container",
    "Check test runner container name", "Create test runner container", "Start test runner container",
    "Check PostgreSQL readiness", "Measure PostgreSQL volume capacity", "Prepare vector extension",
    "Inspect PostgreSQL container", "Inspect Redis container", "Inspect test runner container",
    "Read PostgreSQL identity", "Read Redis identity", "Verify locked environment and service configuration",
    "Verify separate-database migration smoke",
    "Bootstrap offline checkpoints", "Verify checkpoint readiness and closed connections",
    "Measure PostgreSQL files", "Measure WAL files",
))

# This supervisor records the actual pytest exit even when the monitor interrupts.
SUPERVISOR = r'''
import json, os, pathlib, signal, subprocess, sys, time
phase = sys.argv[1]
pathlib.Path('/tmp/' + phase + '.pid').write_text(str(os.getpid()))
args = ['python', '-B', '-m', 'pytest', 'tests/', '-p', 'no:cacheprovider']
if phase == 'collect':
    args += ['--collect-only', '-q']
else:
    args += ['--basetemp', '/tmp/b010-full', '-vv', '--tb=short', '--durations=30',
             '--maxfail=1', '-o', 'faulthandler_timeout=60', '--junitxml=/tmp/full.xml']
started = time.monotonic()
child_environment = os.environ.copy()
if phase == 'full':
    child_environment['B010_SESSION_DIAGNOSTICS'] = '1'
with open('/tmp/' + phase + '.log', 'wb') as output:
    child = subprocess.Popen(args, stdout=output, stderr=subprocess.STDOUT, start_new_session=True, env=child_environment)
    def interrupt(signum, frame):
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGINT)
            try: child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGTERM)
                try: child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    code = child.wait()
pathlib.Path('/tmp/' + phase + '.result.json').write_text(json.dumps({
    'pytest_exit': code, 'seconds': round(time.monotonic() - started, 3)}))
sys.exit(0)
'''

PROGRESS = r'''
import json, pathlib, re
p = pathlib.Path('/tmp/' + PHASE + '.log')
data = p.read_bytes() if p.exists() else b''
done = len(re.findall(rb'^tests/[^\r\n]+ (?:PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)(?: |$)', data, re.M))
pidfile = pathlib.Path('/tmp/' + PHASE + '.pid')
pid = pidfile.read_text().strip() if pidfile.exists() else ''
alive = pid.isdecimal() and (pathlib.Path('/proc') / pid).is_dir()
print(json.dumps({'completed': done, 'bytes': len(data), 'supervisor_alive': alive}))
'''

VERIFY = r'''
import asyncio, importlib.metadata as md, json, os, pathlib, re, socket, sys, tomllib
import psycopg, redis.asyncio as redis
assert sys.version_info[:2] == (3, 12)
assert not pathlib.Path('/work/.env').exists() and not pathlib.Path('/work/.venv').exists()
assert not any(k.startswith(('AWS_', 'GOOGLE_', 'GCP_', 'UPSTASH_', 'OPENAI_', 'ANTHROPIC_',
    'MAILGUN_', 'LANGFUSE_', 'LANGSMITH_', 'GITHUB_', 'ACTIONS_')) for k in os.environ)
assert {name for _, name in socket.if_nameindex()} == {'lo'}
assert len(pathlib.Path('/proc/net/route').read_text().splitlines()) == 1
assert all(line.split()[-1] == 'lo' for line in pathlib.Path('/proc/net/ipv6_route').read_text().splitlines())
locked = tomllib.loads(pathlib.Path('/work/uv.lock').read_text())
normalize = lambda name: re.sub(r'[-_.]+', '-', name).lower()
allowed = {}
for package in locked['package']:
    allowed.setdefault(normalize(package['name']), set()).add(package['version'])
versions = {}
for dist in md.distributions():
    name = normalize(dist.metadata['Name'])
    assert dist.version in allowed.get(name, set()), 'Installed distribution outside lock'
    versions[name] = dist.version
with psycopg.connect(os.environ['DATABASE_URL'].replace('postgresql+psycopg://', 'postgresql://'), application_name='b010_qualification_helper') as conn:
    row = conn.execute("SELECT current_database(), current_user, current_schema(), (SELECT system_identifier::text FROM pg_control_system()), (SELECT extversion FROM pg_extension WHERE extname='vector')").fetchone()
    assert row[:3] == ('foreman_test', 'b010_qual', 'public') and row[3] == PGID and row[4]
    for setting in ('fsync', 'synchronous_commit', 'full_page_writes'):
        assert conn.execute('SHOW ' + setting).fetchone()[0] == 'on'
    autovacuum = conn.execute('SHOW autovacuum').fetchone()[0]
    assert autovacuum == 'off'
    assert not conn.execute("SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()").fetchone()
assert conn.closed
async def check():
    client = redis.Redis.from_url(os.environ['LOCAL_REDIS_URL'])
    try: assert (await client.info('server'))['run_id'] == REDISID
    finally: await client.aclose()
asyncio.run(check())
import app.main
from app.core.config import settings
assert not settings.demo_intake_enabled and not settings.checkpoint_auto_setup
assert settings.email_delivery_mode == 'simulated' and not settings.langfuse_enabled
assert not settings.openai_api_key and not settings.anthropic_api_key and not settings.mailgun_api_key
assert not settings.upstash_redis_rest_url and not settings.upstash_redis_rest_token
for name, module in list(sys.modules.items()):
    file = getattr(module, '__file__', None)
    if (name == 'app' or name.startswith('app.')) and file:
        assert pathlib.Path(file).resolve().is_relative_to('/work/app')
print(json.dumps({'python': sys.version.split()[0], 'distributions': versions, 'identities_verified': True, 'database_probe_closed': conn.closed, 'disposable_postgres_autovacuum': autovacuum}))
'''

READINESS = r'''
import asyncio, json
from app.checkpointer.postgres_saver import setup_checkpointer
from app.documents.ingestion import cleanup_resource
async def check():
    checkpoint = await setup_checkpointer()
    driver = checkpoint.connection
    try:
        cursor = await driver.execute("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()) AS others")
        assert not (await cursor.fetchone())['others']
    finally:
        await cleanup_resource(checkpoint.close, 'qualification readiness connection')
    assert driver.closed and checkpoint.connection is None
    print(json.dumps({'preparation_connections_closed': True, 'preparation_other_sessions': 0}))
asyncio.run(check())
'''


MIGRATION_SMOKE = r'''
import contextlib, io, json, os
import psycopg
from sqlalchemy.engine import make_url
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

test_url = make_url(os.environ['DATABASE_URL'])
assert test_url.drivername == 'postgresql+psycopg' and test_url.host == '127.0.0.1'
assert test_url.port == 5432 and test_url.database == 'foreman_test' and not test_url.query
migration_url = test_url.set(database='foreman_migration_smoke')
def dsn(url):
    return url.set(drivername='postgresql').render_as_string(hide_password=False)
def identity(connection, database):
    row = connection.execute("SELECT current_database(),current_user,current_schema(),(SELECT system_identifier::text FROM pg_control_system()),(SELECT oid FROM pg_database WHERE datname=current_database())").fetchone()
    assert row[:4] == (database, 'b010_qual', 'public', PGID)
    return row[4]
def pristine(connection):
    assert connection.execute("SELECT to_regclass('public.alembic_version'),to_regprocedure('public.foreman_guard_email_reservation()')").fetchone() == (None, None)

with psycopg.connect(dsn(test_url), autocommit=True) as connection:
    test_oid = identity(connection, 'foreman_test')
    pristine(connection)
    assert not connection.execute("SELECT 1 FROM pg_database WHERE datname='foreman_migration_smoke'").fetchone()
    connection.execute('CREATE DATABASE foreman_migration_smoke')
assert connection.closed
with psycopg.connect(dsn(migration_url)) as connection:
    assert identity(connection, 'foreman_migration_smoke') != test_oid
    connection.execute('CREATE EXTENSION vector')
assert connection.closed

original = os.environ['DATABASE_URL']
try:
    os.environ['DATABASE_URL'] = migration_url.render_as_string(hide_password=False)
    config = Config('alembic.ini')
    heads = set(ScriptDirectory.from_config(config).get_heads())
    assert heads
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        command.upgrade(config, 'head')
finally:
    os.environ['DATABASE_URL'] = original
with psycopg.connect(dsn(migration_url)) as connection:
    assert identity(connection, 'foreman_migration_smoke') != test_oid
    assert {row[0] for row in connection.execute('SELECT version_num FROM public.alembic_version')} == heads
    assert connection.execute("SELECT to_regprocedure('public.foreman_guard_email_reservation()') IS NOT NULL").fetchone() == (True,)
assert connection.closed
with psycopg.connect(dsn(test_url)) as connection:
    assert identity(connection, 'foreman_test') == test_oid
    pristine(connection)
    assert not connection.execute("SELECT 1 FROM pg_stat_activity WHERE datname IN ('foreman_test','foreman_migration_smoke') AND pid<>pg_backend_pid()").fetchone()
assert connection.closed
print(json.dumps({'migration_smoke': {'passed': True, 'database_identity_verified': True,
    'separate_from_pytest': True, 'pytest_database_pristine': True,
    'connections_closed': True, 'head_count': len(heads)}}))
'''


def approved_context(environment, event):
    """Validate GitHub's actual push/PR context without replacing its ref or SHA."""
    try:
        if (environment.get('GITHUB_ACTIONS') != 'true'
                or environment.get('RUNNER_ENVIRONMENT') != 'github-hosted'
                or environment.get('GITHUB_REPOSITORY') != REPOSITORY
                or not re.fullmatch(r'[0-9a-f]{40}', environment.get('GITHUB_SHA', ''))
                or event['repository']['full_name'] != REPOSITORY):
            return False
        ref = environment.get('GITHUB_REF')
        if environment.get('GITHUB_EVENT_NAME') == 'push':
            return (ref in {BRANCH, *(f'refs/heads/{name}' for name in CI_BRANCHES)}
                    and event['ref'] == ref and event['after'] == environment['GITHUB_SHA']
                    and event['deleted'] is False)
        if environment.get('GITHUB_EVENT_NAME') == 'pull_request':
            pull = event['pull_request']
            number = event['number']
            return (event['action'] in {'opened', 'synchronize', 'reopened'}
                    and type(number) is int and number > 0 and pull['number'] == number
                    and pull['state'] == 'open' and ref == f'refs/pull/{number}/merge'
                    and pull['base']['repo']['full_name'] == REPOSITORY
                    and pull['base']['ref'] in CI_BRANCHES
                    and environment.get('GITHUB_BASE_REF') == pull['base']['ref']
                    and environment.get('GITHUB_HEAD_REF') == pull['head']['ref'])
    except (KeyError, TypeError, AttributeError):
        pass
    return False


class Refused(Exception):
    pass


def command_error_category(output):
    output = output.lower()
    for category, markers in (
        ("storage_exhausted", ("no space left on device", "disk quota exceeded")),
        ("memory_exhausted", ("out of memory", "cannot allocate memory")),
        ("database_starting_or_stopping", ("database system is starting up", "database system is shutting down")),
        ("database_connection_refused", ("connection refused", "no such file or directory\n\tis the server running")),
        ("extension_unavailable", ('extension "vector" is not available',)),
        ("verification_failed", ("assertionerror",)),
        ("container_not_running", ("is not running",)),
    ):
        if any(marker in output for marker in markers):
            return category
    return "command_nonzero"


def sanitized_junit(raw):
    """Rebuild XML; never pass through text, attributes, names or properties."""
    root = ET.fromstring(raw)
    cases = list(root.iter("testcase"))
    counts = dict(passed=0, failed=0, errors=0, skipped=0, windows_skips=0)
    coverage = {name: [0, 0] for name in (
        "test_demo_intake_redis", "test_demo_intake_combined", "test_local_redis",
        "test_email_database_privileges")}
    safe = ET.Element("testsuite", name="b010", tests=str(len(cases)))
    for index, case in enumerate(cases):
        duration = float(case.get("time", "0"))
        if not 0 <= duration < 100000:
            raise Refused("invalid_junit_duration")
        item = ET.SubElement(safe, "testcase", name=f"case-{index + 1}", time=str(duration))
        outcome = next((key for key in ("failure", "error", "skipped") if case.find(key) is not None), None)
        key = {None: "passed", "failure": "failed", "error": "errors", "skipped": "skipped"}[outcome]
        counts[key] += 1
        if outcome:
            detail = ET.SubElement(item, outcome, message="Details withheld from public evidence")
            if outcome != "skipped":
                text = case.find(outcome).text or ""
                positions = re.findall(r"(?m)^((?:app|tests|scripts)/[A-Za-z0-9_/]+\.py):(\d+):", text)
                detail.text = "\n".join(f"{file}:{int(line)}" for file, line in positions if Path(file).is_file())
        if outcome == "skipped":
            reason = ET.tostring(case.find("skipped"), encoding="unicode")
            if "Windows Job Object" in reason or "Windows file sharing runtime test" in reason:
                counts["windows_skips"] += 1
        for module, values in coverage.items():
            if module in case.get("classname", "").split("."):
                values[0] += 1
                values[1] += outcome is None
    for key, value in (("failures", counts["failed"]), ("errors", counts["errors"]), ("skipped", counts["skipped"])):
        safe.set(key, str(value))
    return ET.tostring(safe, encoding="unicode"), counts, coverage


class Qualification:
    def __init__(self):
        self.root = Path.cwd().resolve()
        self.private = Path(tempfile.mkdtemp(prefix="b010-private-", dir=os.environ["RUNNER_TEMP"]))
        self.public = Path(os.environ["RUNNER_TEMP"]) / "b010-public"
        self.public.mkdir(exist_ok=False)
        for name in ("resources.jsonl", "diagnostics.jsonl"):
            (self.public / name).touch()
        self.serial = 0
        self._pytest_running = False
        self.owned = []
        suffix = os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
        if not re.fullmatch(r"\d+-\d+", suffix):
            raise Refused("invalid_run_identity")
        self.prefix = "foreman-b010-full-qual-" + suffix
        self.pg, self.redis, self.runner = (self.prefix + ending for ending in ("-pg", "-redis", "-runner"))
        self.volume = self.prefix + "-pgdata"
        self.image = self.prefix + "-python:locked"
        self.summary = {"status": "incomplete", "source_commit": os.environ["GITHUB_SHA"],
                        "lock_sha256": LOCK_SHA256, "collection_count": None, "pytest_exit": None,
                        "phase": "preflight", "cleanup_ok": False,
                        "monitoring": "filesystem_and_container_only", "helper_sql_during_pytest_attempts": 0}
        self.save()

    def save(self):
        (self.public / "summary.json").write_text(json.dumps(self.summary, indent=2) + "\n")

    def command_failure(self, step, exit_code, started, category):
        resources = {key: self.summary[key] for key in (
            "startup_available_bytes", "startup_docker_free_bytes", "volume_free_bytes") if key in self.summary}
        try:
            resources["runner_filesystem_free_bytes"] = shutil.disk_usage(self.private).free
            available = re.search(r"^MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)
            if available:
                resources["host_available_bytes"] = int(available[1]) * 1024
        except OSError:
            pass
        failure = {"step": step, "exit_code": exit_code,
                   "seconds": round(time.monotonic() - started, 3), "category": category,
                   "resources": resources}
        if "command_failure" not in self.summary:
            self.summary["command_failure"] = failure
        self.save()
        print("B010 command failure: " + json.dumps(failure), flush=True)

    def run(self, args, *, input=None, timeout=60, check=True, step=None):
        preparation = self.summary["phase"] == "preflight" and not getattr(self, "_closing", False)
        if preparation and step not in PREPARATION_STEPS:
            raise Refused("unlabelled_preparation_command")
        if preparation:
            print("B010 preparation: " + step, flush=True)
        started = time.monotonic()
        self.serial += 1
        output = self.private / f"command-{self.serial}.log"
        with output.open("wb") as stream:
            try:
                result = subprocess.run(args, input=input.encode() if input is not None else None,
                                        stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
            except subprocess.TimeoutExpired:
                if preparation:
                    self.command_failure(step, None, started, "command_timeout")
                raise Refused("command_timeout") from None
            except OSError:
                if preparation:
                    self.command_failure(step, None, started, "command_launch_failed")
                raise Refused("command_launch_failed") from None
        if check and result.returncode:
            if preparation:
                self.command_failure(step, result.returncode, started, command_error_category(output.read_text(errors="replace")))
            raise Refused("command_failed")
        return result.returncode, output.read_text(errors="replace")

    def docker(self, *args, **kwargs):
        return self.run(["docker", *args], **kwargs)

    def inspect(self, name, *, step=None):
        return json.loads(self.docker("inspect", name, step=step)[1])[0]

    def python(self, code, *, step=None):
        return self.docker("exec", "-i", self.runner, "python", "-B", "-", input=code, step=step)[1]

    def capacity(self, minimum_memory=4 * GIB, minimum_disk=10 * GIB):
        memory = int(re.search(r"^MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)[1]) * 1024
        root = self.docker("info", "--format", "{{.DockerRootDir}}", step="Read Docker storage root")[1].strip()
        free = int(self.run(["sudo", "-n", "df", "-B1", "--output=avail", root], step="Measure Docker filesystem capacity")[1].splitlines()[-1])
        if memory < minimum_memory or free < minimum_disk:
            raise Refused("insufficient_host_capacity")
        return memory, free

    def create(self, name, args, role):
        if self.docker("container", "inspect", name, check=False, step="Check " + role + " container name")[0] == 0:
            raise Refused("container_name_in_use")
        self.docker("create", "--name", name, "--label", "foreman.qualification=" + self.prefix, *args, step="Create " + role + " container")
        self.owned.append(name)
        self.docker("start", name, step="Start " + role + " container")

    def prepare(self):
        memory, disk = self.capacity()
        self.summary["initial_available_bytes"] = memory
        self.summary["initial_docker_free_bytes"] = disk
        docker_memory = int(self.docker("info", "--format", "{{.MemTotal}}", step="Read Docker memory capacity")[1])
        if docker_memory < 3 * GIB:
            raise Refused("insufficient_docker_capacity")
        self.summary["docker_memory_bytes"] = docker_memory
        if hashlib.sha256((self.root / "uv.lock").read_bytes()).hexdigest() != LOCK_SHA256:
            raise Refused("lock_mismatch")
        head = self.run(["git", "rev-parse", "HEAD"], step="Verify source commit")[1].strip()
        if head != self.summary["source_commit"]:
            raise Refused("source_commit_mismatch")
        for image, step in zip(IMAGES, ("Pull Python image", "Pull PostgreSQL image", "Pull Redis image")):
            self.docker("pull", image, timeout=240, step=step)
        context = self.private / "build"
        context.mkdir()
        for name in ("pyproject.toml", "uv.lock"):
            shutil.copyfile(self.root / name, context / name)
        (context / "Dockerfile").write_text(
            "FROM python:3.12-slim\nRUN python -m pip install --no-cache-dir uv==0.10.4\n"
            "WORKDIR /opt/qualification\nCOPY pyproject.toml uv.lock ./\n"
            "RUN uv sync --locked --group dev --python 3.12 --no-python-downloads\n"
            'ENV PATH="/opt/qualification/.venv/bin:${PATH}"\n'
            "ENV PYTHONDONTWRITEBYTECODE=1\nWORKDIR /work\n")
        self.docker("build", "--tag", self.image, str(context), timeout=600, step="Build locked Python environment")
        self.summary["images"] = {name: self.inspect(name, step=step)["Id"] for name, step in zip(
            (*IMAGES, self.image), ("Inspect Python image", "Inspect PostgreSQL image", "Inspect Redis image", "Inspect locked Python image"))}
        memory, disk = self.capacity()
        self.summary["startup_available_bytes"] = memory
        self.summary["startup_docker_free_bytes"] = disk
        if self.docker("volume", "inspect", self.volume, check=False, step="Check qualification volume name")[0] == 0:
            raise Refused("volume_name_in_use")
        self.docker("volume", "create", "--label", "foreman.qualification=" + self.prefix, self.volume, step="Create qualification volume")
        self.create(self.pg, ["--network", "none", "--memory", "512m", "--cpus", "1",
            "--mount", f"type=volume,source={self.volume},target=/var/lib/postgresql/data",
            "-e", "POSTGRES_USER=b010_qual", "-e", "POSTGRES_PASSWORD=b010-disposable-only",
            "-e", "POSTGRES_DB=foreman_test", "--pull=never", IMAGES[1],
            "postgres", "-c", "listen_addresses=127.0.0.1", "-c", "autovacuum=off"], "PostgreSQL")
        for attempt in range(30):
            if self.docker("exec", self.pg, "pg_isready", "-U", "b010_qual", "-d", "foreman_test", check=False, step="Check PostgreSQL readiness")[0] == 0:
                break
            time.sleep(1)
        else:
            raise Refused("postgres_not_ready")
        volume_free = int(self.docker("exec", self.pg, "df", "-Pk", "/var/lib/postgresql/data", step="Measure PostgreSQL volume capacity")[1].splitlines()[-1].split()[3]) * 1024
        if volume_free < 10 * GIB:
            raise Refused("insufficient_volume_capacity")
        self.summary["volume_free_bytes"] = volume_free
        self.sql("CREATE EXTENSION vector;", step="Prepare vector extension")
        self.create(self.redis, ["--network", "container:" + self.pg, "--memory", "128m", "--cpus", "0.5",
            "--tmpfs", "/data:rw,size=33554432", "--pull=never", IMAGES[2],
            "redis-server", "--bind", "127.0.0.1", "--port", "6379", "--appendonly", "no"], "Redis")
        args = ["--network", "container:" + self.pg, "--memory", "2g", "--cpus", "2"]
        fingerprint = hashlib.sha256()
        for name in MOUNTS:
            path = self.root / name
            for file in sorted(path.rglob("*") if path.is_dir() else [path]):
                if file.is_symlink():
                    raise Refused("source_symlink")
                if file.is_file():
                    fingerprint.update(file.relative_to(self.root).as_posix().encode() + b"\0" + file.read_bytes())
            args += ["--mount", f"type=bind,source={path},target=/work/{name},readonly"]
        self.summary["mounted_source_sha256"] = fingerprint.hexdigest()
        environment = {"ENVIRONMENT": "local", "SECRET_KEY": "b010-synthetic-test-only",
            "DATABASE_URL": "postgresql+psycopg://b010_qual:b010-disposable-only@127.0.0.1:5432/foreman_test",
            "LOCAL_REDIS_URL": "redis://127.0.0.1:6379", "B010_DISPOSABLE_REDIS": "1",
            "DEMO_INTAKE_ENABLED": "false", "CHECKPOINT_AUTO_SETUP": "false",
            "EMAIL_DELIVERY_MODE": "simulated", "LOG_LEVEL": "INFO"}
        environment["TEST_DATABASE_URL"] = environment["DATABASE_URL"]
        for key, value in environment.items():
            args += ["-e", key + "=" + value]
        self.create(self.runner, [*args, "--pull=never", self.image, "sleep", "infinity"], "test runner")
        pg = self.inspect(self.pg, step="Inspect PostgreSQL container")
        assert pg["Config"]["Cmd"] == ["postgres", "-c", "listen_addresses=127.0.0.1", "-c", "autovacuum=off"]
        self.summary["disposable_postgres_startup_verified"] = True
        assert pg["HostConfig"]["NetworkMode"] == "none" and not pg["HostConfig"]["PortBindings"]
        assert len(pg["Mounts"]) == 1 and pg["Mounts"][0]["Name"] == self.volume
        assert not pg["HostConfig"].get("Tmpfs")
        for name, step in ((self.redis, "Inspect Redis container"), (self.runner, "Inspect test runner container")):
            data = self.inspect(name, step=step)
            assert data["HostConfig"]["NetworkMode"] == "container:" + pg["Id"]
            assert not data["HostConfig"]["PortBindings"]
        mounts = self.inspect(self.runner, step="Inspect test runner container")["Mounts"]
        assert len(mounts) == len(MOUNTS)
        assert {m["Destination"] for m in mounts} == {"/work/" + name for name in MOUNTS}
        assert all(m["Type"] == "bind" and not m["RW"] for m in mounts)
        pgid = self.sql("SELECT system_identifier FROM pg_control_system();", step="Read PostgreSQL identity").strip()
        info = self.docker("exec", self.redis, "redis-cli", "INFO", "server", step="Read Redis identity")[1]
        redisid = re.search(r"^run_id:([^\r\n]+)", info, re.M)[1]
        result = self.python("PGID=" + repr(pgid) + "\nREDISID=" + repr(redisid) + "\n" + VERIFY, step="Verify locked environment and service configuration")
        self.summary["environment"] = json.loads(result)
        self.summary.update(json.loads(self.python("PGID=" + repr(pgid) + "\n" + MIGRATION_SMOKE,
                                                  step="Verify separate-database migration smoke")))
        self.docker("exec", self.runner, "python", "-B", "scripts/recover-interrupted.py",
            "--host", "127.0.0.1", "--port", "5432", "--database", "foreman_test", "--apply",
            "--workers-stopped", "--resources-stopped", "--maintenance-stopped", "checkpoint-bootstrap", step="Bootstrap offline checkpoints")
        self.summary.update(json.loads(self.python(READINESS, step="Verify checkpoint readiness and closed connections")))
        self.summary.update(self.filesystem_usage())
        self.save()

    def interrupt(self, phase, proc):
        self.python("import os, signal\nfrom pathlib import Path\np=Path('/tmp/" + phase + ".pid')\nos.kill(int(p.read_text()), signal.SIGINT)")
        proc.wait(timeout=45)

    def sql(self, query, *, step=None):
        if self._pytest_running:
            self.summary["helper_sql_during_pytest_attempts"] += 1
            raise Refused("helper_database_access_during_pytest")
        return self.docker("exec", "-e", "PGAPPNAME=b010_qualification_helper", self.pg, "psql", "-U", "b010_qual", "-d", "foreman_test",
                           "-At", "-v", "ON_ERROR_STOP=1", "-c", query, step=step)[1]

    def filesystem_usage(self):
        # File sizes are observational, not a transactionally consistent database size.
        values = {}
        for name, path in (("cluster_file_bytes", "/var/lib/postgresql/data"),
                           ("wal_directory_bytes", "/var/lib/postgresql/data/pg_wal")):
            output = self.docker("exec", self.pg, "find", path, "-ignore_readdir_race",
                                 "-type", "f", "-printf", "%s\\n", step="Measure WAL files" if name == "wal_directory_bytes" else "Measure PostgreSQL files")[1]
            sizes = [int(line) for line in output.splitlines()]
            if any(size < 0 for size in sizes):
                raise Refused("invalid_filesystem_measurement")
            values[name] = sum(sizes)
        return values

    def append(self, name, value):
        with (self.public / name).open("a") as stream:
            stream.write(json.dumps(value) + "\n")

    def diagnostics(self):
        self.append("diagnostics.jsonl", {"kind": "process_status",
            "container_running": [bool(self.inspect(name)["State"]["Running"]) for name in self.owned]})

    def phase(self, phase, limit):
        self.summary["phase"] = phase
        self.save()
        print("B010 phase: " + phase, flush=True)
        self.python("from pathlib import Path\nPath('/tmp/supervisor.py').write_text(" + repr(SUPERVISOR) + ")")
        if self.summary.get("preparation_connections_closed") is not True:
            raise Refused("preparation_connection_cleanup_unverified")
        self._pytest_running = True
        output = (self.private / (phase + "-exec.log")).open("wb")
        proc = subprocess.Popen(["docker", "exec", self.runner, "python", "-B", "/tmp/supervisor.py", phase],
                                stdout=output, stderr=subprocess.STDOUT)
        started = last_progress = time.monotonic()
        completed = 0
        interrupted = False
        monitor_failure = None
        try:
            while proc.poll() is None:
                time.sleep(2)
                if time.monotonic() - started < 30:
                    continue
                progress = json.loads(self.python("PHASE=" + repr(phase) + "\n" + PROGRESS))
                if progress["completed"] > completed:
                    completed, last_progress = progress["completed"], time.monotonic()
                memory, disk = self.capacity(512 * 1024 ** 2, 2 * GIB)
                storage = self.filesystem_usage()
                usage = self.docker("stats", "--no-stream", "--format", "{{.MemPerc}}|{{.CPUPerc}}", *self.owned)[1]
                samples = [[float(value.rstrip("%")) for value in line.split("|")] for line in usage.splitlines()]
                running = [bool(self.inspect(name)["State"]["Running"]) for name in self.owned]
                self.append("resources.jsonl", {"phase": phase, "seconds": round(time.monotonic() - started),
                    "completed": completed, "host_available_bytes": memory, "docker_free_bytes": disk,
                    **storage, "container_memory_percent": [item[0] for item in samples],
                    "container_cpu_percent": [item[1] for item in samples], "container_running": running,
                    "supervisor_alive": progress["supervisor_alive"]})
                print(f"B010 progress: {completed} cases completed", flush=True)
                stalled = time.monotonic() - last_progress
                if stalled >= 120:
                    self.diagnostics()
                if time.monotonic() - started > limit or stalled >= 240 or progress["bytes"] > 64 * 1024 ** 2:
                    interrupted = True
                    self.summary[phase + "_interrupted"] = True
                    self.interrupt(phase, proc)
                    break
                # Sampling is bounded to approximately 30 seconds, including command time.
                for _ in range(14):
                    if proc.poll() is not None:
                        break
                    time.sleep(2)
            self.summary[phase + "_docker_exit"] = proc.wait(timeout=45)
        except (Refused, subprocess.TimeoutExpired) as exc:
            monitor_failure = exc
            interrupted = True
            self.summary[phase + "_interrupted"] = True
            try:
                self.interrupt(phase, proc)
            except (Refused, subprocess.TimeoutExpired):
                pass
            self.summary[phase + "_docker_exit"] = proc.poll()
        finally:
            output.close()
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
        result = json.loads(self.python("from pathlib import Path\nprint(Path('/tmp/" + phase + ".result.json').read_text())"))
        self._pytest_running = False  # Supervisor wrote this only after pytest exited.
        self.summary[phase + "_pytest_exit"] = result["pytest_exit"]
        self.summary[phase + "_seconds"] = result["seconds"]
        if phase == "collect":
            text = self.python("from pathlib import Path\nprint(Path('/tmp/collect.log').read_text())")
            match = re.search(r"(?:^|\n)(\d+) tests? collected", text)
            if not match:
                raise Refused("collection_count_unavailable")
            self.summary["collection_count"] = int(match[1])
        else:
            self.summary["pytest_exit"] = result["pytest_exit"]
            terminal = self.python("from pathlib import Path\nprint(Path('/tmp/full.log').read_text())")
            selected = re.search(r"collected (\d+) items?", terminal)
            deselected = re.search(r"\b(\d+) deselected\b", terminal)
            self.summary["execution_collection_count"] = int(selected[1]) if selected else None
            self.summary["deselected"] = int(deselected[1]) if deselected else 0
            raw = self.python("from pathlib import Path\nprint(Path('/tmp/full.xml').read_text())")
            safe, counts, coverage = sanitized_junit(raw)
            (self.public / "junit.xml").write_text(safe)
            self.summary["counts"], self.summary["integration_coverage"] = counts, coverage
            self.summary["reported_cases"] = sum(counts[key] for key in ("passed", "failed", "errors", "skipped"))
            diagnostics = self.python("from pathlib import Path\np=Path('/tmp/b010-session-diagnostics.jsonl')\nprint(p.read_text() if p.exists() else '')")
            records = [validate_record(json.loads(line)) for line in diagnostics.splitlines() if line.strip()]
            for record in records:
                self.append("diagnostics.jsonl", record)
            self.summary["session_diagnostic_records"] = len(records)
        self.save()
        if monitor_failure is not None:
            raise Refused("monitor_failed")
        if interrupted or self.summary[phase + "_docker_exit"] or result["pytest_exit"]:
            raise Refused("pytest_incomplete_or_failed")

    def execute(self):
        self.prepare()
        self.phase("collect", 300)
        self.phase("full", 1500)
        counts = self.summary["counts"]
        coverage = self.summary["integration_coverage"]
        if (self.summary["reported_cases"] != self.summary["collection_count"]
                or self.summary["execution_collection_count"] != self.summary["collection_count"]
                or self.summary["deselected"] or counts["failed"]
                or counts["errors"] or counts["skipped"] != counts["windows_skips"]
                or any(not total or passed != total for total, passed in coverage.values())):
            raise Refused("coverage_incomplete")
        if hashlib.sha256((self.root / "uv.lock").read_bytes()).hexdigest() != LOCK_SHA256:
            raise Refused("lock_mismatch")
        if self.run(["git", "status", "--porcelain", "--untracked-files=all"])[1].strip():
            raise Refused("checkout_mutated")
        self.summary["status"] = "passed"

    def close(self):
        self._closing = True
        ok = True
        for name in reversed(self.owned):
            try:
                data = self.inspect(name)
                if data["Config"]["Labels"].get("foreman.qualification") != self.prefix:
                    raise Refused("cleanup_ownership_mismatch")
                self.docker("stop", "--time", "10", name, timeout=30)
            except (Refused, KeyError):
                ok = False
        self.summary["cleanup_ok"] = ok
        if not ok:
            self.summary["status"] = "incomplete"
        self.save()
        # No volume/image deletion or pruning; hosted VM disposal ends their lifetime.


def self_check():
    diagnostic_self_check()
    environment = dict(GITHUB_ACTIONS='true', RUNNER_ENVIRONMENT='github-hosted',
        GITHUB_REPOSITORY=REPOSITORY, GITHUB_SHA='a' * 40, GITHUB_EVENT_NAME='push')
    for ref in (BRANCH, 'refs/heads/main', 'refs/heads/testing'):
        push = dict(repository={'full_name': REPOSITORY}, ref=ref, after='a' * 40, deleted=False)
        assert approved_context(dict(environment, GITHUB_REF=ref), push)
        assert not approved_context(dict(environment, GITHUB_REF='refs/heads/other'), push)
        assert not approved_context(dict(environment, GITHUB_REF=ref), dict(push, after='b' * 40))
        assert not approved_context(dict(environment, GITHUB_REF=ref), dict(push, deleted=True))
    pull = dict(repository={'full_name': REPOSITORY}, action='synchronize', number=7,
        pull_request={'number': 7, 'state': 'open', 'base': {'ref': 'main', 'repo': {'full_name': REPOSITORY}},
                      'head': {'ref': 'untrusted-contribution', 'repo': {'full_name': 'contributor/fork'}}})
    environment.update(GITHUB_EVENT_NAME='pull_request', GITHUB_REF='refs/pull/7/merge',
                       GITHUB_BASE_REF='main', GITHUB_HEAD_REF='untrusted-contribution')
    assert approved_context(environment, pull)
    for key, value in (('GITHUB_EVENT_NAME', 'pull_request_target'), ('GITHUB_REF', 'refs/heads/main'),
                       ('GITHUB_REPOSITORY', 'other/repo'), ('GITHUB_BASE_REF', 'other'),
                       ('GITHUB_SHA', 'invalid'), ('RUNNER_ENVIRONMENT', 'self-hosted')):
        assert not approved_context(dict(environment, **{key: value}), pull)
    assert not approved_context(environment, {})
    assert command_error_category("PRIVATE: database system is shutting down") == "database_starting_or_stopping"
    assert command_error_category("PRIVATE: No space left on device") == "storage_exhausted"
    assert command_error_category("PRIVATE: AssertionError") == "verification_failed"
    assert command_error_category("PRIVATE: unrecognized failure") == "command_nonzero"
    tree = ast.parse(Path(__file__).read_text())
    prepare = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "prepare")
    for call in (node for node in ast.walk(prepare) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        if call.func.attr in ("run", "docker", "inspect", "python", "sql"):
            assert any(keyword.arg == "step" for keyword in call.keywords)
    ast.parse(SUPERVISOR)
    ast.parse("PHASE='full'\n" + PROGRESS)
    ast.parse("PGID='synthetic'\nREDISID='synthetic'\n" + VERIFY)
    ast.parse(READINESS)
    ast.parse("PGID='synthetic'\n" + MIGRATION_SMOKE)
    raw = '<testsuite><properties><property value="PRIVATE"/></properties><testcase name="PRIVATE" classname="PRIVATE" time="1"><failure message="PRIVATE">PRIVATE</failure><system-out>PRIVATE</system-out></testcase><testcase time="0"/></testsuite>'
    safe, counts, coverage = sanitized_junit(raw)
    assert "PRIVATE" not in safe and "system-out" not in safe and "properties" not in safe
    assert counts["failed"] == 1 and counts["passed"] == 1 and not any(map(any, coverage.values()))
    assert ET.fromstring(safe).get("tests") == "2"
    fixture = ('<testsuite><testcase classname="tests.integration.test_demo_intake_redis" time="0"/>'
               '<testcase time="0"><skipped message="Windows Job Object runtime test"/></testcase></testsuite>')
    _, counts, coverage = sanitized_junit(fixture)
    assert counts["windows_skips"] == 1 and coverage["test_demo_intake_redis"] == [1, 1]
    try:
        sanitized_junit('<testsuite><testcase time="nan"/></testsuite>')
    except Refused:
        pass
    else:
        raise AssertionError("Non-finite JUnit duration accepted")
    print("B010 helper self-check passed; no services or tests started")


def main():
    if sys.argv[1:] == ["--self-check"]:
        self_check()
        return 0
    try:
        event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
    except (KeyError, OSError, ValueError):
        event = None
    if sys.argv[1:] or sys.platform != "linux" or not approved_context(os.environ, event):
        print("B010 refused: requires an approved hosted push or pull request context")
        return 2
    try:
        qualification = Qualification()
    except Exception:
        print("B010 refused: evidence initialization failed")
        return 2
    def terminate(signum, frame):
        raise Refused("job_interrupted")
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        qualification.execute()
    except Refused as exc:
        qualification.summary["reason"] = str(exc)
    except Exception:
        qualification.summary["reason"] = "qualification_internal_error"
    finally:
        qualification.close()
    passed = qualification.summary["status"] == "passed"
    print("B010 result: " + ("passed" if passed else "incomplete_or_failed"))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
