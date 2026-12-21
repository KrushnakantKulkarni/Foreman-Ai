# Foreman AI - RootSign Integration

## Overview

Foreman AI is a multi-tenant agent platform with
human approval for consequential tool execution.

RootSign 0.7.0 provides tamper-evident execution
evidence for authorized tool calls.

Foreman remains the authorization authority.
RootSign does not introduce a second approval gate.

## Architecture

Automatic execution:

Authenticated request
-> Ownership validation
-> Tool allowlist validation
-> RootSign session
-> Tenant-scoped RAG execution
-> Sanitized action record
-> Session seal

Sensitive execution:

Authenticated approval
-> Approval and run validation
-> Atomic execution claim
-> Database commit
-> RootSign session
-> Mock email execution
-> Sanitized action record
-> Session seal
-> Persist execution result

## Integration points

- app/tools/audit.py
- app/agents/execution.py
- app/api/routes/threads.py
- app/core/config.py
- app/main.py

## Configuration

Auditing is disabled by default.

Enable local auditing using environment variables:

    AUDIT_ENABLED=true
    AUDIT_DATA_DIR=~/.foreman/audit

RootSign is configured with:

- Backend: JSONL
- Record loss policy: fail
- SDK version: 0.7.0

Audit sessions are stored under:

    ~/.foreman/audit/sessions/

## Evidence and privacy

Each audited execution records:

- Tool name
- Authenticated user ID
- Thread ID
- Run ID
- Approval ID, when applicable
- Sanitized completion status
- Action hashes
- Session seal

Raw email recipients, subjects, bodies, RAG queries,
retrieved document contents and tool results are
not passed into RootSign's traced function.

The original tool result remains available to Foreman.

RootSign's auto_authorized label does not represent
Foreman's human approval decision. The approval ID
correlates evidence with Foreman's approval record.

## Failure policy

If session creation fails, the tool does not execute.

If action persistence or session sealing fails after
execution, the error propagates.

For sensitive tools, the committed execution claim
prevents automatic reexecution.

Uncertain outcomes require manual reconciliation.

## Verification

Install dependencies:

    uv sync --frozen

Run the targeted integration suite using the
configured foreman_test database:

    uv run pytest tests/integration/test_full_execution_loop.py -v

Verify an audit session:

    uv run rootsign verify --local <session-file>

Expected result: VALID.

Modify a copy of the recorded run ID without
recomputing hashes and verify the modified file.

Expected result: TAMPERED.

Never modify the original evidence.

## Test results

Local verification on December 20, 2026:

- RootSign integration suite: 14 passed
- Full regression: 244 passed
- Existing skipped tests: 2
- Existing warnings: 8
- Integration commit: b53692f

Verified scenarios:

- Audit-enabled and disabled execution
- Automatic RAG execution
- Approved and rejected email execution
- Duplicate execution prevention
- Sensitive payload exclusion
- Correlation identifiers
- Handler failure evidence
- Concurrent session isolation
- Tampered evidence detection
- Session-open persistence failure
- Action-record persistence failure
- Session-close persistence failure
- Durable execution claims after audit failure

## SDK compatibility feedback

On Windows, capturing CLI output through a Python
subprocess can trigger UnicodeEncodeError when
the CLI prints a Unicode checkmark using CP1252.

Workaround:

    PYTHONIOENCODING=utf-8

The test subprocess explicitly uses UTF-8 encoding.

## Limitations

- Email execution is mocked.
- JSONL auditing is local and opt-in.
- Multi-worker production safety is not established.
- Local storage is unsuitable for ephemeral deployments
  without durable storage configuration.
- Audit files contain internal correlation identifiers
  and require appropriate access controls.
- Sanitized hashes do not prove exact raw payload identity.
- Tamper-evident evidence is not tamper-proof storage.
- Manual reconciliation is not yet automated.
- GitHub CI and external maintainer review are pending.
