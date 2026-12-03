# Operational Runbooks

These procedures use synthetic identifiers only. Never copy database URLs, tokens, applicant
identifiers, document contents, bucket names, or provider credentials into tickets or logs.

## PostgreSQL connectivity, pool saturation, and migrations

1. Check `GET /ready` and authenticated `GET /admin/ops/summary`. A database component status of
   `UNAVAILABLE` means the gateway cannot reach its decision ledger; do not retry evaluations or
   finalizations with new idempotency keys.
2. From the service environment, check DNS resolution for the configured database hostname and
   TCP reachability to its configured port. Do not print or paste the connection string.
3. Check database-side active connections, pool saturation, and recent connection-limit or timeout
   events. Compare them with the deployed pool configuration and active gateway replica count.
   Scale or reduce concurrency only with the database owner's approval.
4. After connectivity is restored, verify the deployed schema with `python -m alembic current`.
   Compare it with the source head using `python -m alembic heads`; this release expects
   `0013_outbox_queue_reconciliation`.
5. Apply `python -m alembic upgrade head` only through the approved deployment procedure and only
   after confirming the target environment and a current backup. Do not run downgrades or test
   fixtures against production. Recheck `/ready` and the application logs after deployment.

## ClamAV outage and document-storage reconciliation

1. If readiness reports `malware_scanner: UNAVAILABLE`, uploads must remain fail-closed and return
   HTTP 503. Confirm the configured ClamAV service is reachable from the gateway network and that
   its TCP daemon answers `PING`; do not switch production to the development heuristic scanner.
2. Check scanner health/version and service logs without collecting document bytes, applicant
   names, or identifiers. Restore the daemon or its network path, then verify the component status
   with `/ready`.
3. If uploads fail on object storage, inspect `object_storage` readiness and provider-side service
   status. Do not manually promote quarantined objects or bypass checksum/integrity checks.
4. Review the scheduled cleanup job output for per-item failures. Referenced objects are retained;
   only objects older than the 60-minute grace period and unreferenced in the ledger are eligible
   for orphan deletion.
5. Escalate failed deletions to the storage owner. Retry reconciliation only after confirming the
   intended deployment, retention policy, and private bucket.

## External verification outages and protected locks

1. Use the sanitized `verification_providers` statuses in `/ready` and the verification error
   reason codes. `UNAVAILABLE` or `ERROR` is a fail-closed HTTP 503; do not mark a check verified
   manually or retry with altered evidence.
2. Confirm provider service health, credentials by secret reference/rotation metadata, rate limits,
   and network reachability. Never copy credential values or applicant request/response data into
   incident channels.
3. Route ambiguous or unavailable checks to the authorized compliance triage queue and monitor
   the configured SLA. Escalate overdue items to the senior underwriter/compliance on-call owner.
4. `SANCTIONS_MATCH` and confirmed `FRAUD` locks are non-overridable. Preserve the audit trail and
   escalate to compliance/legal; do not clear, reopen, or replay a case to bypass the lock.
5. Restore the approved provider integration, then rerun the case-specific check using the existing
   idempotency contract and verify its trusted status, freshness, and audit event.

## Outbox dead-letter backlog

1. An authorized ADMIN or AUDITOR can inspect events with `GET /admin/outbox?status=DEAD_LETTER`.
   Use `GET /admin/ops/summary` for aggregate backlog counts; do not export payloads into tickets.
2. Diagnose the sink/service outage from the event type, safe error code, and sanitized worker logs.
   Confirm the downstream supports `X-Idempotency-Key` before replay.
3. After recovery, an MFA-authenticated ADMIN may replay one approved event with
   `POST /admin/outbox/{event_id}/replay`. Replay resets attempts and is immutably audited.
4. Verify the event leaves the dead-letter state and the downstream acknowledges the same
   idempotency key. Do not mass-replay until the sink and downstream deduplication are confirmed.

## Daily retention job failure

1. The Modal retention/orphan reconciliation job is scheduled daily at 02:00 UTC. Check its
   completion output, `aegis_retention_runs_total`, failure details, and the `failed_items` count.
2. Confirm the job is targeting the approved deployment and that database/object-storage
   connectivity is healthy. Resolve permissions, network, or metadata errors before retrying.
3. With the operations owner approving the environment and cleanup window, invoke
   `modal run src/serving/modal_app.py::cleanup_expired_documents`.
4. Confirm the structured result reports deleted snapshots/documents/objects and any remaining
   failures. Re-run only when needed; never broaden prefixes or manually delete objects referenced
   by document metadata.
5. Escalate repeated failures to the storage/database owner and preserve the `SYSTEM` audit event.
