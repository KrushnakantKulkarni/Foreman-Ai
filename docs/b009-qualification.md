# B009 controlled email qualification

Qualified scope: private staging runtime `3422c55051bd6b2c650708903ada715ed689d9e7`, 29 December 2026. Unrestricted production release remains **NO-GO**. Invokes are disabled and email delivery is simulated after the canary.

## Functional result

One separately authorized real email attempt used the Mailgun US sandbox, the exact approved recipient/subject/body, the normal human-decision and durable reservation path, and mandatory RootSign auditing. A deterministic proposal avoided paid AI calls. No automatic retries or additional recipients were used.

The provider accepted the request; the email reservation settled as `provider_accepted`; approval execution and its thread completed. The recipient manually confirmed the expected subject, sandbox sender and exact body in Gmail **Spam**, with a **sender authentication warning**. This qualifies the controlled delivery path within the private scope. Inbox placement, authenticated-sender readiness and unrestricted production deliverability remain unqualified. The owner supplied authentication results of SPF PASS, DKIM PASS and DMARC FAIL for domain alignment under a quarantine policy. No sender-authentication code or DNS changes were made, and this evidence does not qualify a production sending identity.

## Controls retained

- Simulated delivery is the default. Real mode requires an explicit controlled window and enabled invocation admission.
- The account must have active owner-approved demo access and independently recorded mailbox verification. The canary used a dedicated non-owner account; owner privileges alone do not bypass real-email eligibility.
- Recipient, verified account address and exact allowlist must agree. Sandbox recipient authorization provides an additional provider-side restriction.
- Explicit human approval binds the proposal's delivery mode and exact content; a simulated proposal cannot be upgraded into a real send.
- PostgreSQL serializes admission: one lifetime admitted attempt per approved demo user and three globally per UTC day. Committed dispatch claims, uniqueness constraints and immutable ledger evidence prevent unsafe redispatch/reset.
- Runtime privileges cannot write mailbox verification fields, remove reservations or disable the relevant protections. Operator verification remains separately privileged.
- RootSign session/action correlation and the session seal verified VALID offline, under the service identity and after isolated restore. Raw recipient, subject, body and credential were absent from the audit.

The canary consumed one user allowance and one UTC-day slot. No ledger/audit evidence was deleted or reset. Invokes were returned to false and real mode to simulated even though the attempt succeeded; an independent safety reset was armed during the window. Provider acceptance and manual receipt are recorded separately.

## Verification scope

| Evidence | Result |
| --- | --- |
| Focused backend suite | 146 passed, zero failures/errors/skips; PostgreSQL 16/pgvector and isolated Redis; mocked providers. |
| Approval-loop variants | All seven passed, including the downstream persistence, checkpoint, replay/privacy and audit assertions. |
| Registration correction | Actual restricted login could register/authenticate; protected-field assignments and self demo approval were rejected; operator verification and owner demo approval worked. |
| Frontend qualification | Clean TypeScript/Vite production build passed; deployed assets matched the qualified payload. Direct trusted-HTTPS login, session restoration, workspace/conversations navigation and logout passed. |
| Access boundaries | Non-tester API, login, workspace and app JavaScript requests returned 403; forwarded-header spoofing did not bypass access. Public portfolio content/restrictions were preserved. |
| Live canary | One admitted attempt, provider acceptance, settled ledger, completed approval/thread, valid correlated RootSign seal, recipient-confirmed Gmail Spam receipt. |
| Recovery | Coordinated off-VM PostgreSQL/RootSign backup passed checksum read-back and isolated PostgreSQL 16 restore, including consumed quota, settled acceptance and the new audit seal. |
| Post-window state | Invokes disabled, email simulated, readiness passed, financial counters unchanged; no paid AI calls. |

Registration compatibility was corrected in `9d3fc00`. The four outdated response dictionaries were corrected in test-only commit `3422c55` to assert the exact `email_deliveries` summary. Strict response equality and the existing downstream assertions were preserved. The third test parameter `None` means no injected audit failure.

These are focused B009 results, not a claim that the historical complete backend regression is green. The prior baseline's conditional full-suite record remains documented in the README.

## Message-count reconciliation

The operator rechecked one durable application dispatch marker, one accepted resume response, one settled reservation and one provider message ID. The recipient supplied Gmail's original Message-ID; it exactly matches the provider ID retained in the ledger and acceptance record.

The owner reported exactly one received Gmail canary and two Mailgun Logs events: Accepted at 13:54:45 UTC and Delivered at 13:54:46 UTC on 29 December 2026. Both events have the same sender and recipient. The SMTP response was `2.0.0 OK DMARC:Quarantine`; the delivered SMTP identifier matches Gmail headers. These are two lifecycle events for the confirmed message, with **no evidence of a second send**.

Evidence boundaries: the Gmail metadata and Mailgun Logs details are owner-supplied, not independently queried through an account-management key. Individual Mailgun event Message-IDs were not expanded. The full canary Message-ID match between Gmail and the ledger is exact. The earlier search-result count is superseded by this explicit message-level reconciliation.

Private evidence retains the recipient identity, message/provider IDs, internal correlations, operational topology, audit files and backup generations. They are deliberately excluded from this public summary. No live key is required in public documentation.

## Operational status

The [public portfolio](https://foreman-ai-platform.vercel.app/) remains a static walkthrough. The interactive application remains tester-only. This qualification does not authorize public access expansion, new provider calls, further email attempts, deployments, privilege changes or history rewriting.

[Email database privileges](b009-email-database-privileges.md) · [RootSign integration](rootsign-integration.md)
