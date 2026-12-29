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
-> Simulated email or quota-reserved real sandbox delivery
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

Auditing is disabled by default for local development. B009 real delivery requires auditing to be enabled and fails closed without it.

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
- Sanitized completion status and real-email delivery outcome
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

## B009 private staging verification

On 29 December 2026, runtime `3422c55` completed the seven parameterized approval-loop variants and the full 146-case focused suite with zero failures, errors or skips. One separately authorized real Mailgun sandbox attempt then completed through the normal approval, reservation and RootSign execution path without paid AI calls or retries. Its reservation settled as `provider_accepted`, and the correlated session seal verified VALID offline under the service identity and again after isolated backup restore.

The recipient manually confirmed the exact message and sandbox sender in Gmail Spam, with a sender authentication warning. The owner reported SPF PASS, DKIM PASS and DMARC FAIL for domain alignment with quarantine policy. Gmail's Message-ID matches the ledger's provider ID; owner-supplied Mailgun Logs show Accepted and Delivered lifecycle events for the same message, with SMTP `2.0.0 OK DMARC:Quarantine` and a delivered SMTP identifier matching Gmail headers. One received message is confirmed, with no evidence of a second send. Inbox placement and production sender authentication remain unqualified. [B009 qualification](b009-qualification.md)

## SDK compatibility feedback

On Windows, capturing CLI output through a Python
subprocess can trigger UnicodeEncodeError when
the CLI prints a Unicode checkmark using CP1252.

Workaround:

    PYTHONIOENCODING=utf-8

The test subprocess explicitly uses UTF-8 encoding.

## Limitations

- Email is simulated by default. One separately approved B009 sandbox canary was accepted and received in Gmail Spam with a sender authentication warning; production deliverability remains unqualified.
- JSONL auditing is locally stored and opt-in for simulated/local work; it is mandatory for real email delivery.
- Multi-worker production safety is not established.
- Local storage is unsuitable for ephemeral deployments
  without durable storage configuration.
- Audit files contain internal correlation identifiers
  and require appropriate access controls.
- Sanitized hashes do not prove exact raw payload identity.
- Tamper-evident evidence is not tamper-proof storage.
- Manual reconciliation is not yet automated.
- GitHub CI and external maintainer review are pending.
