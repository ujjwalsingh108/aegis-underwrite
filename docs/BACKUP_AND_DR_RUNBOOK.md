# Backup, PITR, and Disaster Recovery Runbook

These are proposed operational targets, not evidence of an enabled backup policy or a completed
restore drill. Obtain risk, legal, and database-owner approval before treating them as SLAs.
Perform recovery only in an isolated recovery project/branch; never repoint or overwrite the
production source branch during validation.

## Recovery objectives

| Data class | Examples | Target RPO | Target RTO | Recovery expectations |
|---|---|---:|---:|---|
| Decision ledger and compliance audit | `decisions`, `security_audit_events` | 5 minutes | 4 hours | Restore to a Neon PITR point, preserve append-only triggers, reconcile outbox state, and obtain business/compliance sign-off before reopening writes. |
| Ephemeral case evidence | `case_input_snapshots`, `document_extractions`, extracted tables/corrections | 1 hour | 8 hours | Restore metadata to the selected PITR point; reconcile private objects. Evidence may require re-upload/reprocessing if the selected recovery point predates its metadata or object retention. |

Neon PITR is project-level and restores the PostgreSQL branch as a whole; the different targets
above are service objectives, not separate database backup frequencies. Object-storage versioning,
retention, and restore are independent and must be confirmed with the storage owner.

## Neon point-in-time branch recovery

1. Declare the incident, pause underwriting writes/finalizations, and capture the incident time,
   observed data-loss window, current branch, active application revision, and required approvals.
   Do not copy database URLs, applicant content, or credentials into the incident record.
2. Select a recovery timestamp inside the configured Neon PITR history. In the Neon Console,
   select the affected project and create a **new recovery branch** from the source branch at the
   approved timestamp. Do not reset, delete, or overwrite the source branch.
3. Give the recovery branch a unique, clearly marked name. Create a read/write endpoint, database,
   and temporary recovery role with least privilege. Retrieve its connection details through the
   approved secret channel; never put the URI in Terraform outputs, command logs, tickets, or chat.
4. Point a quarantined recovery deployment at the new branch and use synthetic/test identities
   only. Keep the public production service paused until integrity checks and owner approvals pass.
5. Compare the restored schema with source head:

   ```powershell
   $env:DATABASE_URL = "<recovery branch URL from secret manager>"
   python -m alembic current
   python -m alembic heads
   ```

   The required source head is `0013_outbox_queue_reconciliation`. If behind, apply the reviewed
   forward migrations to the recovery branch only:

   ```powershell
   python -m alembic upgrade head
   python -m alembic current
   ```

6. Validate the decision/audit ledger, application-case counts, recent finalizations, verification
   provenance, and outbox states against incident-period records and independent operational
   evidence. Do not edit or delete final decisions or audit rows to make counts match.
7. Verify append-only triggers, then reconcile external storage and pending event delivery as
   described below. Keep the recovered branch isolated until the storage owner and compliance
   owner approve the result.
8. Reconfigure the service to use the recovery branch only through the approved deployment
   process. Verify `/health`, `/ready`, synthetic authorization, and read-only ledger checks before
   resuming writes. Preserve the source branch until the incident owner authorizes its disposition.

## Post-restore integrity checklist

### Alembic and immutability

Run on the recovery branch:

```sql
SELECT version_num FROM alembic_version;

SELECT c.relname AS table_name, t.tgname AS trigger_name
FROM pg_trigger AS t
JOIN pg_class AS c ON c.oid = t.tgrelid
WHERE NOT t.tgisinternal
  AND (
    (c.relname = 'decisions' AND t.tgname = 'trg_decisions_append_only')
    OR
    (c.relname = 'security_audit_events' AND t.tgname = 'trg_security_audit_append_only')
  )
ORDER BY c.relname;
```

Both named triggers must exist. If either is absent, keep writes paused and repair the recovery
branch through reviewed migrations; do not disable append-only protection.

### Reconcile database metadata and private objects

1. Configure the recovery deployment with the matching private object-storage credentials and
   confirm the bucket is the isolated staging/recovery bucket.
2. Run the existing cleanup job using the recovery deployment's secrets:

   ```powershell
   modal run src/serving/modal_app.py::cleanup_expired_documents
   ```

   This executes expiry cleanup and `DocumentService.reconcile_orphan_objects()` with its
   60-minute grace period. Review `failed_items`; never delete a referenced object manually.
3. Confirm known restored document records still resolve to checksum-matching objects. Objects
   without restored `document_extractions` metadata are treated as orphans; verify the selected
   PITR timestamp and storage retention before allowing their removal.
4. Verify expired snapshots/documents were removed according to retention and that final decisions
   and security audit records remain present.

### Resume committed outbox delivery

1. Inspect outbox counts through `/ready` and authenticated `/admin/outbox`. `PENDING` and
   `FAILED_RETRYABLE` rows are eligible for scheduled retry; confirm the webhook secret reference
   and downstream idempotency support before dispatch.
2. Run the existing dispatcher once from the recovery deployment:

   ```powershell
   modal run src/serving/modal_app.py::dispatch_outbox_events
   ```

3. Verify events progress to `DELIVERED` or to the expected retry schedule. An authorized,
   fresh-MFA ADMIN may use `POST /admin/outbox/{event_id}/replay` only for `FAILED_RETRYABLE` or
   `DEAD_LETTER` events after diagnosing the cause. Never edit outbox rows directly.
4. Confirm no decision or `security_audit_events` row was lost, altered, or deleted during
   recovery. Obtain compliance and database-owner sign-off before lifting the write pause.

## Closeout

Record only the selected recovery timestamp, branch identifier, migration head, trigger check,
aggregate counts, reconciliation summary, RPO/RTO achieved, approvals, and remaining failures.
Keep connection strings, user identifiers, PAN/Aadhaar, document contents, and provider credentials
out of the report.
