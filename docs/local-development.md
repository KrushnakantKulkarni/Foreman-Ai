# Local backend development on Windows

Use `scripts/start-local.ps1` for a host-run FastAPI process. It starts the project's `.venv` Python from any working directory and binds the API to `127.0.0.1:8000`. It does not start Docker, install packages, edit `.env`, run migrations, or stop another process.

## Prerequisites

- Windows PowerShell 5.1 or later and Python 3.12 in `.venv`.
- Docker Desktop, a healthy local PostgreSQL service published on `127.0.0.1:5433`, and local Redis published on `127.0.0.1:6379`.
- An existing local database named `foreman` with its schema already prepared. The launcher does not create or reset it.
- An existing `.env` with a valid `SECRET_KEY` and `DATABASE_URL` using `postgresql+psycopg`, host `127.0.0.1` or `localhost`, port `5433`, and database `foreman`. The URL must not contain query parameters, including `host`, `hostaddr`, `port`, or `service` routing overrides. Never point this launcher at `foreman_test` or a remote database.
- The launcher's inherited environment must omit `PGHOST`, `PGHOSTADDR`, `PGPORT`, `PGDATABASE`, `PGSERVICE`, `PGSERVICEFILE`, `PGSYSCONFDIR`, `PGTARGETSESSIONATTRS`, `PGLOADBALANCEHOSTS`, and `PGOPTIONS`. The launcher rejects these variables before connectivity checks or application startup, even if a variable is empty or matches the local target. It does not clear or override them.
- No effective Upstash REST URL or token. `ENVIRONMENT` must be `local` or unset. `LOCAL_REDIS_URL` may be unset or exactly `redis://127.0.0.1:6379`.

Synchronize the already approved lockfile manually when needed:

```powershell
uv sync --locked
```

The launcher never performs this step. Keep credentials in the ignored local `.env` or process environment; do not copy them into this guide or command history.

## Start local dependencies manually

From the repository root, start only the services needed for a host-run API:

```powershell
docker compose up -d db redis
```

Check their health using Docker Desktop or `docker compose ps`. The Compose Redis service publishes port 6379 only on loopback. Do not run `docker compose up app` for this host-run workflow, because that would also occupy port 8000. Docker lifecycle remains manual.

## Start the backend

Close or coordinate with the owner of any existing process on port 8000 first. The launcher refuses an occupied port and never terminates it. From any working directory:

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File 'E:\Foreman-Ai\scripts\start-local.ps1'
```

`RemoteSigned` applies only to this PowerShell process. It does not change the machine or user execution policy. If your policy already permits local scripts, you can invoke the file directly with `&`.

The script resolves the repository root from its own location and selects `.venv\Scripts\python.exe` explicitly. It validates the application's effective database URL and Redis settings before opening a network connection. The PostgreSQL probe uses the validated application database target. It then checks port 8000 with an exclusive Windows socket bind, runs bounded PostgreSQL `SELECT 1` and Redis `PING` probes, and starts `app.main:application` with Uvicorn on `127.0.0.1:8000` without reload. The script selects `redis://127.0.0.1:6379` only inside the child Python process; the caller's environment, working directory, and `.env` stay unchanged.

The child selects `asyncio.WindowsSelectorEventLoopPolicy` before asynchronous probes and Uvicorn startup. This is required for the installed Psycopg async driver on Windows. Linux and cloud startup commands are unchanged.

## Verify

In a separate terminal:

```powershell
(Invoke-WebRequest 'http://127.0.0.1:8000/health').StatusCode
(Invoke-WebRequest 'http://127.0.0.1:8000/ready').StatusCode
```

Both should return `200` after a successful startup. `/ready` requires both PostgreSQL and Redis. Frontend development continues to call the same-origin Vite `/api` proxy, whose backend target is `http://127.0.0.1:8000`; browser cookie and CSRF verification still needs a real browser.

## Troubleshooting

- **Interpreter or dependencies:** If the launcher reports the interpreter or dependency stage, confirm `.venv\Scripts\python.exe` exists and run `uv sync --locked` manually. It never installs packages itself.
- **Configuration:** Remove effective Upstash REST values for this local workflow. Resolve any explicit nonlocal `ENVIRONMENT` or conflicting `LOCAL_REDIS_URL`. Verify the effective `DATABASE_URL` points to the local `foreman` database and contains no query parameters; the launcher does not rewrite unsafe values.
- **PostgreSQL routing environment:** If startup fails at this stage, use a launch environment that omits all the PostgreSQL variables listed under Prerequisites. The diagnostic reports the failed stage without printing variable values.
- **Port 8000:** A running backend or another process occupies the port. Coordinate a shutdown with its owner; the launcher does not kill it. Check the listener with `Get-NetTCPConnection -LocalPort 8000 -State Listen`.
- **Dependency connectivity:** Confirm PostgreSQL and Redis are healthy and reachable on ports 5433 and 6379. The launcher has bounded probes and exits nonzero on failure. Its failure message names only the failed stage, not passwords, tokens, or complete connection strings. Uvicorn's detailed exception logging is suppressed during startup because startup exceptions may contain credentials. After successful startup, normal Uvicorn INFO, WARNING, and ERROR logging resumes, including request and shutdown logs.
- **Readiness 503:** Check both services and the selected local Redis mode. `/health` alone does not prove dependency readiness.

## Shutdown

Stop only the foreground backend started by this script with Ctrl+C in its terminal. In the verified run, backend PID 13268 exited gracefully and released port 8000 while PostgreSQL and Redis remained healthy. After restart, backend PID 17832 returned HTTP 200 for both `/health` and `/ready`. Do not terminate an unrelated process on port 8000. Stop Docker services separately only when no other local task needs them; the script does not manage their lifecycle.
