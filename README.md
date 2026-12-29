# Foreman AI

Foreman AI is a web app that helps teams find answers in their own documents and control what an AI assistant is allowed to do. It can show the source behind an answer and ask a person to approve a sensitive action before it runs.

## Why it matters

| Real-world problem | How Foreman helps |
| --- | --- |
| Finding an answer takes time, and a confident guess can lead to a bad decision. | The assistant searches the user's documents and can cite the passage it used. |
| An automated action can affect customers or coworkers. | A person can approve or reject sensitive actions, such as a proposed email. |
| Shared tools can expose private information or run up unexpected bills. | The app keeps each user's work separate, checks spending limits before paid calls, and records authorized tool activity. |

## Live portfolio

**[Explore the Foreman AI portfolio](https://foreman-ai-platform.vercel.app/)**

The public portfolio is a static walkthrough. The interactive application on Google Cloud is restricted to approved testers. Hosted AI calls are currently disabled (`INVOKES_ENABLED=false`), email delivery is simulated, and unrestricted production release is **NO-GO**.

## Demonstration video

Walkthrough video pending. It will cover adding a document, asking a question with a source citation, reviewing a simulated email approval, and inspecting usage and audit evidence.

<!-- DEMO_VIDEO: Insert the published walkthrough link here. -->

[Architecture](#architecture) · [Agent execution](#agent-execution-and-human-approval) · [RAG](#retrieval-augmented-generation-rag) · [Verification](#verification) · [Deployment](#deployment-and-recovery) · [Local development](#local-development) · [Acknowledgments](#acknowledgments--special-thanks)

## Architecture

Google Cloud staging runs one FastAPI worker behind Nginx. The React workspace uses a same-origin `/api` proxy. PostgreSQL holds application state, LangGraph checkpoints, vectors and financial reservations. Redis handles rate limits and leases.

```mermaid
flowchart TB
    Public["Public visitor"] --> Nginx
    Tester["Approved tester"] --> Nginx

    subgraph GCP["Google Cloud Compute Engine"]
        Nginx["Nginx HTTPS"] --> Landing["Public static portfolio"]
        Nginx -->|"Tester-only routes"| UI["React and TypeScript workspace"]
        UI -->|"Same-origin /api"| Nginx
        Nginx -->|"Restricted API proxy"| API["FastAPI on loopback"]
        API --> Auth["Authentication and owner checks"]
        Auth --> Graph["LangGraph orchestration"]
        Graph --> Policy["Tool policy and human approval"]
        API --> Admission["Rate, concurrency and spend admission"]
        Graph --> Admission
        Policy --> Tools["Authorized tool handlers"]
        Tools -->|"Query embedding admission"| Admission
        Auth --> DB[("PostgreSQL 16 and pgvector")]
        Graph -->|"Checkpoints"| DB
        Admission -->|"Reservations and settlement"| DB
        Tools -->|"Owned chunk retrieval"| DB
        Tools --> Audit[("RootSign audit archive")]
    end

    Tools -->|"Verified, approved and quota-reserved email"| Mailgun["Mailgun sandbox; real delivery default-off"]
    Admission --> Redis["Upstash Redis REST"]
    Admission --> Claude["Anthropic chat and synthesis"]
    Admission --> OpenAI["OpenAI embeddings"]
    DB --> Backup["Private Cloud Storage backup"]
    Audit --> Backup
```

## Agent execution and human approval

The backend authenticates the caller, resolves the owned thread, checks invocation and resource admission, and meters provider calls. The model proposes a response or tool call. The backend validates the proposal and controls execution.

```mermaid
flowchart TD
    Start["Invoke an owned thread"] --> Gate["Check invocation flag and resource admission"]
    Gate --> Chat["Reserve exposure and call chat provider"]
    Chat --> Proposal{"Model output"}
    Proposal -->|"Direct answer"| Result["Persist outcome and return response"]
    Proposal -->|"Tool proposal"| Validate["Validate tool, arguments and allowlist"]
    Validate -->|"Invalid or disallowed"| Refuse["Refuse execution"]
    Validate -->|"Allowed retrieval"| Search["Search owned documents and record audit event"]
    Search --> Synthesis["Synthesize with tools disabled when evidence exists"]
    Synthesis --> Result
    Validate -->|"Sensitive action"| Pause["Persist approval and checkpoint"]
    Pause --> Decision{"Human decision"}
    Decision -->|"Reject"| Rejected["Record rejection"]
    Decision -->|"Approve"| EmailGate["Check mode, verified recipient and email admission"]
    EmailGate --> Execute["Execute approved email and record audit event"]
    Rejected --> Result
    Execute --> Result
```

The supported Anthropic tool paths are `search_knowledge_base` and `send_email`. An allowed knowledge-base search can run automatically. Email requires explicit human approval and defaults to simulated delivery. Controlled real delivery uses Mailgun's sandbox and additionally requires an active owner-approved demo account, operator-verified account mailbox, exact recipient allowlist, enabled invocation admission and mandatory RootSign auditing.

Real delivery reserves one lifetime attempt per approved demo user and at most three admitted attempts globally per UTC day in PostgreSQL before dispatch. The runtime cannot verify mailboxes or delete/reset email reservations. Duplicate and uncertain outcomes preserve consumed allowance and require operator reconciliation. Approval decisions, checkpoints and idempotency records support safe continuation and replay handling. [B009 qualification and limitations](docs/b009-qualification.md) · [Database privilege boundaries](docs/b009-email-database-privileges.md)

## Retrieval-Augmented Generation (RAG)

```mermaid
flowchart LR
    subgraph Ingestion["Ingestion and indexing"]
        Upload["Upload document"] --> Parse["Bounded parsing and text chunking"]
        Parse --> Embed["Separate embedding request"]
        Embed --> Vectors[("Owned chunks and OpenAI vectors")]
    end

    subgraph Retrieval["Question and answer"]
        Question["User question"] --> Proposal["Anthropic proposes knowledge search"]
        Proposal --> Query["OpenAI query embedding"]
        Query --> Rank["Filter by owner and rank by cosine similarity"]
        Rank --> Context["Bounded source context"]
        Context --> Synthesis["Anthropic synthesis with tools disabled"]
        Synthesis --> Answer["Answer and validated source references"]
    end
    Vectors --> Rank
```

- Upload and embedding are separate operations. `POST /documents/{id}/embed` indexes an owned upload with OpenAI `text-embedding-3-small`.
- Retrieval filters chunks by the authenticated user, then ranks eligible vectors using pgvector. Indexed upload metadata carries filenames, chunk indices and page numbers where available.
- The synthesis stage receives bounded source context and checks that references such as `[S1]` match the returned sources. An empty search produces an insufficient-evidence response.

## Security and governance

| Boundary | Release implementation |
| --- | --- |
| Authentication | Short-lived JWT access tokens, cookie-based refresh, CSRF checks and login-attempt limits. |
| Authorization | Server-side owner scoping for agents, threads and documents. Hosted qualification checked that foreign resources returned HTTP 404. |
| Tool control | Configured allowlists, proposal validation and a backend approval path for sensitive execution. |
| Request and resource control | Redis rate limits and leases, bounded parser workers, Linux PDF subprocess resource limits and cleanup checks. |
| Replay and interruption | Durable idempotency records preserve completed responses and mark eligible interrupted operations as outcome unknown. |
| Financial shutdown | A persisted invocation flag blocks paid paths. The hosted database guard lets the runtime turn the flag off and reserves re-enablement for an operator. |

### Financial admission

Each paid chat or embedding request reserves a bounded cost before dispatch. The PostgreSQL ledger enforces per-account and platform limits, settles known usage and retains uncertain exposure. A charge above its reservation can trigger the kill switch.

```mermaid
sequenceDiagram
    participant Backend
    participant Ledger as PostgreSQL ledger
    participant Provider as Model provider
    Backend->>Ledger: Check limits and reserve exposure
    alt Admitted
        Ledger-->>Backend: Durable reservation
        Backend->>Provider: Bounded request
        alt Known usage
            Provider-->>Backend: Result and usage
            Backend->>Ledger: Settle actual cost
        else Outcome uncertain
            Backend->>Ledger: Retain uncertain exposure
        end
    else Admission denied
        Ledger-->>Backend: Reject before provider call
    end
```

### RootSign auditing and interrupted work

RootSign records sanitized metadata for authorized retrieval and approved email execution, including user, thread, run and approval identifiers where applicable. The hosted retrieval and controlled real-email canaries verified their audit chains and seals. The release uses the JSONL audit backend. [RootSign integration and verification](docs/rootsign-integration.md)

Operator recovery in `scripts/recover-interrupted.py` coordinates with the worker through PostgreSQL and checks target identity and shutdown preconditions. Execution recovery marks the affected run's outcome unknown and preserves its checkpoint, approval evidence and unsettled exposure. Embedding recovery marks the interrupted attempt failed while preserving existing vectors and its unsettled reservation.

## Verification

The results below distinguish the existing RAG baseline from B009 private staging. The RAG canary exercised a small synthetic document; the separately authorized B009 canary exercised one real sandbox email.

| Check | Result |
| --- | --- |
| Hosted functionality and security | Authentication, CSRF, tenant isolation, workspace management, rate limits and controlled document uploads passed qualification. |
| Hosted RAG | Anthropic chat and synthesis, plus OpenAI document and query embeddings, produced a grounded answer with a source citation. All four provider calls settled. RootSign verification passed. |
| B009 controlled email | Runtime `3422c55`: 146 focused tests and all seven approval-loop variants passed. One real sandbox attempt was accepted, settled and RootSign-verified; the recipient manually confirmed the exact message in Gmail Spam with a sender authentication warning (reported SPF/DKIM pass, DMARC alignment failure/quarantine). One received message reconciles with the ledger and Mailgun Accepted/Delivered lifecycle events. Inbox placement and production sender authentication remain unqualified. [Qualification scope and deliverability limitation](docs/b009-qualification.md) |
| Financial and Redis boundaries | The financial kill switch and staging Redis isolation were verified. |
| Interrupted work | The two targeted execution and embedding recovery cases passed on isolated PostgreSQL 16.15 with pgvector 0.8.6 and Redis 7.4. |
| Deployment recovery | Staging reboot and automatic API startup, HTTPS readiness, coordinated backup, isolated restore and certificate renewal were verified. |

<details>
<summary>Release baseline and recovery test evidence</summary>

Qualified commit `4078ea9f5b1fa028935c015051b78ff4e115beb0`, 29 December 2026.

The earlier Linux regression report included failures. The later isolated PostgreSQL 16 run focused on the two recovery tests in `tests/integration/test_maintenance_recovery.py`. Checkpoint tables were initialized before the focused run.

- `test_execution_exact_recovery_and_rollback` — PASSED
- `test_embedding_recovery_preserves_vectors_attempts_and_exposure` — PASSED
- `2 passed, 1 warning in 116.66s`, `PYTEST_EXIT_CODE=0`

Evidence artifact `gate2-recovery-pg16-verified.log`

SHA-256 `0FDE95F95A7DE16D524A299F818254A6A9FA179B938625A94557162AC7D6A162`

The qualified release has a conditional regression record. Its initial full Linux run recorded 988 passed, 11 failed and 10 skipped. Targeted follow-up runs addressed harness configuration, and a single successful full-suite rerun was not recorded.

</details>

## Deployment and recovery

The Tokyo staging VM uses Nginx for TLS, systemd for automatic startup and loopback listeners for FastAPI and PostgreSQL. The portfolio is public. The interactive routes, authentication, API and uploads are restricted to approved testers. The production decision remains **NO-GO**.

- A daily systemd timer coordinates database and RootSign backups and uploads them with checksums to private Cloud Storage. An isolated restore checked the database and audit archive together.
- The enabled API service started after reboot and passed liveness and readiness checks. Certbot handles renewal and reloads Nginx after a successful renewal. A separate timer checks certificate expiry and whether the live certificate matches the certificate on disk.
- Backup and certificate failure alerts are recorded on the VM. The documented recovery targets are a 24-hour recovery point objective, a two-hour isolated restore objective and a four-hour clean VM rebuild objective.

The qualified lockfile pins `pypdf==7.4.2`. That version is within the affected range for the published PDF memory-exhaustion advisory. PDF handling remains tester-restricted, with parser resource limits in place. [CVE-2026-156183](https://nvd.nist.gov/vuln/detail/cve-2026-156183)

## Technology stack and repository guide

| Layer | Technologies | Where to look |
| --- | --- | --- |
| Web workspace | React 19, TypeScript 6, Vite 8, React Router | [`frontend/`](frontend/) |
| API | Python, FastAPI, Uvicorn, Pydantic | [`app/api/`](app/api/), [`app/main.py`](app/main.py) |
| Orchestration and tools | LangGraph 1.3.2, PostgreSQL checkpoint saver, Anthropic and OpenAI SDKs | [`app/agents/`](app/agents/), [`app/llm/`](app/llm/), [`app/tools/`](app/tools/) |
| Data and admission | PostgreSQL 16, pgvector, SQLAlchemy, psycopg, Alembic, Redis | [`app/db/`](app/db/), [`app/documents/`](app/documents/), [`app/core/`](app/core/), [`alembic/`](alembic/) |
| Audit and observability | RootSign 0.7.0, structured logs, optional Langfuse | [`docs/rootsign-integration.md`](docs/rootsign-integration.md) |
| Testing | pytest, pytest-asyncio and Node's test runner | [`tests/`](tests/), `frontend/tests/` |

The backend package declares Python 3.11 or newer. The Dockerfile and Windows development guide use Python 3.12, and the focused recovery qualification used Python 3.11.18. See [`pyproject.toml`](pyproject.toml), [`uv.lock`](uv.lock) and [the frontend npm lockfile](frontend/package-lock.json) for dependency versions.

## Local development

These commands describe the qualified revision's Windows host-run workflow. Use Python 3.12, `uv`, Docker Compose, Node.js 24 and npm. Verify the checked-out revision before applying release-specific commands. [Windows launcher and troubleshooting](docs/local-development.md)

```powershell
git clone https://github.com/KrushnakantKulkarni/Foreman-Ai.git
Set-Location Foreman-Ai
uv sync --locked
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Set the following values in the ignored local `.env` before starting the services.

| Setting | Local value or purpose |
| --- | --- |
| `ENVIRONMENT` | `local` |
| `DATABASE_URL` | `postgresql+psycopg://<user>:<password>@127.0.0.1:5433/foreman`. Use the local Compose database credentials and a URL without query parameters. The template's `db:5432` address is for container networking. |
| `SECRET_KEY` | A randomly generated local signing secret. |
| `LOCAL_REDIS_URL` | `redis://127.0.0.1:6379`. Leave `UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN` unset. |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` | Leave unset for this workflow. `LLM_PROVIDER` and `LLM_MODEL` select the chat backend and model for separately authorized live tests. |
| `CHECKPOINT_AUTO_SETUP` | `true` for checkpoint table initialization when a checkpointer is opened. Set `false` after schema setup when automatic DDL should be disabled. Alembic manages the application tables. |
| `AUDIT_ENABLED`, `LANGFUSE_ENABLED` | `false` for this workflow. |

Start only PostgreSQL and Redis. The following database commands use the Compose defaults for database name and user. Run them against the disposable local `foreman` database after the services report healthy.

```powershell
docker compose up -d db redis
docker compose ps
```

```powershell
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U foreman -d foreman -c "CREATE EXTENSION IF NOT EXISTS vector;"
uv run alembic upgrade head
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U foreman -d foreman -c "UPDATE feature_flags SET enabled = false WHERE name = 'INVOKES_ENABLED' RETURNING name, enabled;"
```

Confirm the update returns `INVOKES_ENABLED` with `enabled=f`, then start the backend. The launcher requires a free port 8000 and rejects inherited PostgreSQL routing overrides listed in the [local development guide](docs/local-development.md).

```powershell
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File ".\scripts\start-local.ps1"
```

Start the frontend in a separate terminal from the repository root.

```powershell
Set-Location frontend
npm ci
npm run dev
```

Open the URL printed by Vite, usually `http://localhost:5173`. Vite forwards `/api` to `127.0.0.1:8000` and rewrites the auth cookie path. The backend exposes `GET /health` for liveness and `GET /ready` for dependency and worker readiness.

### Test and build

For backend tests, set `TEST_DATABASE_URL` and `DATABASE_URL` to the same disposable loopback PostgreSQL database named `foreman_test`. Enable pgvector in that database. The Windows harness requires port `5433`, a URL without query parameters and an environment without `PG*` variables. Use isolated local Redis where needed, a throwaway `SECRET_KEY`, `AUDIT_ENABLED=false` and mocked provider calls. The fixtures drop and recreate tables in `foreman_test`.

```powershell
uv run pytest -ra
```

From `frontend/`, after `npm ci`:

```powershell
node --import ./tests/ts-loader.mjs --test "tests/*.test.mjs"
npm run lint
npm run build
```

## Acknowledgments & Special Thanks

Special thanks to **[Olasile Abolade](https://github.com/oabolade)** ([@oabolade](https://github.com/oabolade)) and **[RootSign](https://github.com/Providex-AI/rootsign)** by Providex AI.

Foreman AI integrates **RootSign 0.7.0** (configured with its JSONL backend and strict fail policy) to record sanitized, tamper-evident execution evidence for authorized knowledge-base retrieval and approved email calls (simulated by default, with restricted sandbox delivery)—preserving action hashes, correlation identifiers, and session seals while keeping authorization and human approval inside Foreman AI. See [RootSign integration and verification](docs/rootsign-integration.md) for architecture, privacy boundaries, and verification details.

## Author

**Krushnakant Kulkarni**

Backend Engineering | GenAI Engineering | AI Agent Systems

[GitHub](https://github.com/KrushnakantKulkarni) · [kkulkarni4004@gmail.com](mailto:kkulkarni4004@gmail.com)
