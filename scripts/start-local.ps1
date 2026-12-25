#Requires -Version 5.1
$ErrorActionPreference = 'Stop'

$root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    [Console]::Error.WriteLine('Local startup failed at interpreter: .venv\Scripts\python.exe is missing.')
    exit 1
}

$bootstrap = @'
import asyncio
import os
import socket
import sys
from pathlib import Path

stage = "PostgreSQL routing environment"

try:
    routing_variables = (
        "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGSERVICE",
        "PGSERVICEFILE", "PGSYSCONFDIR", "PGTARGETSESSIONATTRS",
        "PGLOADBALANCEHOSTS", "PGOPTIONS",
    )
    if any(name in os.environ for name in routing_variables):
        raise ValueError("Inherited PostgreSQL routing variable")

    stage = "dependencies"
    from dotenv import dotenv_values
    from sqlalchemy.engine import make_url
    import psycopg
    import uvicorn

    stage = "environment and Redis configuration"
    values = dotenv_values(Path.cwd() / ".env")

    def effective(name):
        return os.environ.get(name, values.get(name)) or ""

    if effective("ENVIRONMENT") not in ("", "local"):
        raise ValueError("Nonlocal environment")
    local_url = "redis://127.0.0.1:6379"
    if effective("LOCAL_REDIS_URL") not in ("", local_url):
        raise ValueError("Conflicting local Redis endpoint")

    os.environ["LOCAL_REDIS_URL"] = local_url
    stage = "effective application configuration"
    from app.core.config import settings
    if (settings.environment != "local" or settings.local_redis_url != local_url
            or settings.upstash_redis_rest_url or settings.upstash_redis_rest_token):
        raise ValueError("Effective configuration mismatch")

    stage = "database target"
    database = make_url(settings.database_url)
    if (database.drivername != "postgresql+psycopg"
            or database.host not in ("localhost", "127.0.0.1")
            or database.port != 5433
            or database.database != "foreman"
            or database.query):
        raise ValueError("Unsafe database target")

    stage = "port 8000"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind(("127.0.0.1", 8000))

    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    async def check_database():
        async with asyncio.timeout(5):
            connection = await psycopg.AsyncConnection.connect(
                host=database.host, port=database.port,
                user=database.username, password=database.password,
                dbname=database.database, connect_timeout=3,
            )
            try:
                async with connection.cursor() as cursor:
                    await cursor.execute("SELECT 1")
                    if (await cursor.fetchone()) != (1,):
                        raise RuntimeError("Database probe failed")
            finally:
                await connection.close()

    async def check_redis():
        async with asyncio.timeout(5):
            from app.core.redis_client import redis_command
            if await redis_command("PING") != "PONG":
                raise RuntimeError("Redis probe failed")

    stage = "PostgreSQL connectivity"
    asyncio.run(check_database())
    stage = "Redis connectivity"
    asyncio.run(check_redis())

    stage = "server"
    config = uvicorn.Config(
        "app.main:application", host="127.0.0.1", port=8000,
        reload=False, workers=1, loop="asyncio", log_level="critical",
    )
    class LocalServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                self.config.log_level = "info"
                self.config.configure_logging()

    server = LocalServer(config)
    server.run()
    if not server.started:
        raise RuntimeError("Server did not start")
except KeyboardInterrupt:
    sys.exit(130)
except BaseException:
    print(f"Local startup failed at {stage}. Check the local configuration and services.", file=sys.stderr)
    sys.exit(1)
'@

try {
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = $python
    $start.Arguments = '-'
    $start.WorkingDirectory = $root
    $start.UseShellExecute = $false
    $start.RedirectStandardInput = $true
    $start.EnvironmentVariables['PYTHONUNBUFFERED'] = '1'
    $child = New-Object System.Diagnostics.Process
    $child.StartInfo = $start
    if (-not $child.Start()) { throw 'Child launch failed' }
    $child.StandardInput.Write($bootstrap)
    $child.StandardInput.Close()
    $child.WaitForExit()
    exit $child.ExitCode
} catch {
    [Console]::Error.WriteLine('Local startup failed at child launch. Check the virtual environment interpreter.')
    exit 1
}
