# B009 database privileges

Apply `b009_email_delivery` as the schema owner with live delivery disabled. Apply the grants below before enabling real mode. The existing staging names `foreman_stage_migrate` and `foreman_stage_app` refer to the schema owner and application login. Provision a separate `NOLOGIN` group named `foreman_mailbox_operator` for mailbox operators. Give membership only to authorized operator logins. Grant staging database CONNECT to the operator group if it is restricted. The app login must have no ownership, superuser, role administration, or membership that can assume a privileged role.

The earlier staging table-wide grants override column restrictions. Revoke them directly and remove equivalent inherited or PUBLIC grants. Keep app privileges on unrelated tables. Apply the restrictions before recording the first verification. Clear and independently reverify any records written while the app login still had verification privileges.

```sql
REVOKE INSERT, UPDATE, TRIGGER ON public.users FROM PUBLIC, foreman_stage_app;
GRANT SELECT ON public.users TO foreman_stage_app;
GRANT INSERT (id, email, password_hash, updated_at, created_at)
    ON public.users TO foreman_stage_app;
GRANT UPDATE (is_demo, demo_expires_at, updated_at)
    ON public.users TO foreman_stage_app;

REVOKE ALL ON public.email_delivery_reservations FROM PUBLIC, foreman_stage_app;
GRANT SELECT, INSERT ON public.email_delivery_reservations TO foreman_stage_app;
GRANT UPDATE (dispatch_started_at, outcome, settled_at, provider_message_id)
    ON public.email_delivery_reservations TO foreman_stage_app;

GRANT USAGE ON SCHEMA public TO foreman_mailbox_operator;
GRANT SELECT (id, email), UPDATE (verified_email, email_verified_at, updated_at)
    ON public.users TO foreman_mailbox_operator;
```

The application grants support registration, owner-managed demo decisions, and email admission and settlement. Verify the effective privileges as the app login, including roles it can assume. The app login must lack `INSERT` and `UPDATE` on the verification columns and `DELETE`, `TRUNCATE` and `TRIGGER` on the ledger. It must also lack `TRIGGER` on users and `SET` permission on `session_replication_role`. Foreman checks these boundaries before real admission and again before dispatch. The migration protects ledger identity, dispatch claims and settled outcomes with database triggers.

After an independent mailbox ownership check, run `python -m scripts.verify_demo_mailbox <user-uuid>` with the dedicated operator database configuration. Enter the exact verified account address when prompted. Account address changes clear verification, even if the address is later restored. Mailgun sandbox recipient verification is a separate requirement.

Keep the ledger when rolling back application code. Once it contains a reservation, the migration refuses a schema downgrade. Resolve uncertain records through separately authorized operator reconciliation, with no automatic redispatch.

[PostgreSQL column and table grants](https://www.postgresql.org/docs/16/sql-grant.html) · [PostgreSQL effective privilege checks](https://www.postgresql.org/docs/16/functions-info.html)
