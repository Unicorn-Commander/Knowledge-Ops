# Knowledge-Ops Operations Runbook

## Trust Boundaries

- SQLite is canonical for documents, lifecycle receipts, refresh runs, worker heartbeats, and the deletion outbox.
- The base worker executes local review scans only. No live connector or source-owner deletion adapter is registered by default.
- Queue rows contain logical source identifiers only. Credentials, bearer tokens, URLs with queries, and arbitrary adapter content must not enter SQLite or audit events.
- `/metrics` requires a `knowledge-admin` principal. Configure the scraper with an externally managed, least-privilege bearer token; do not put it in this repository.

## Worker

Start the API and durable scheduler without live credentials:

```bash
docker compose --profile worker up -d --build
knowledge-ops worker --once
knowledge-ops operations-status
```

The production topology makes the worker mandatory and joins it to the existing production networks while keeping live adapters off:

```bash
docker compose -f docker-compose.yml -f docker-compose.bigboy.yml --profile worker up -d --build
```

The Bigboy override sets `KNOWLEDGE_OPS_REQUIRE_WORKER=1`; use the same setting for any other environment where API readiness must fail without a fresh running worker. The worker claims jobs with expiring, renewable leases and fencing tokens. A graceful `SIGINT` or `SIGTERM` releases its leases; an expired lease is safe for another worker to reclaim.

The API, worker, and production SSO proxy run with a read-only root filesystem,
all Linux capabilities dropped, `no-new-privileges`, and a bounded temporary
filesystem. Only `/data` and `/wiki` are writable persistent state. Treat a
request for any additional writable mount or capability as a deployment review.

Connector and deletion adapters are process-owned implementations of `RefreshAdapter` and `DeletionAdapter` in `knowledge_ops.worker`. They must be idempotent, use the supplied idempotency key, return operational counters rather than source content, and source credentials from an external secret manager. Wiring and credentials are external deployment work.

## Metrics And Alerts

The OpenMetrics endpoint exposes finite-state aggregates without worker, job, source, or host identifiers. Suggested starting alerts:

```promql
knowledge_ops_worker_up < 1
increase(knowledge_ops_auth_failures_total[5m]) > 10
increase(knowledge_ops_jwks_stale_fallback_total[5m]) > 0
knowledge_ops_review_backlog{kind="stale"} > 50
knowledge_ops_review_backlog{kind="conflict"} > 10
knowledge_ops_refresh_runs{status="failed"} > 0
knowledge_ops_refresh_last_success_age_seconds{kind="review_scan"} > 90000
knowledge_ops_deletion_pending_projections > 0
knowledge_ops_deletion_outbox{status="failed"} > 0
knowledge_ops_deletion_outbox{status="pending"} > 25
knowledge_ops_source_health_count{status=~"failed|degraded"} > 0
```

Apply a `for` period suited to the polling interval, normally 2-5 minutes. A disabled source is informational until the corresponding external adapter is intentionally enabled.

- Auth failures: inspect bounded `auth.api.*` and `auth.mcp.*` audit rows, issuer/audience configuration, and identity-provider health. Never log the presented token.
- JWKS fallback: signing keys are refreshed after the configured 3600-second TTL. If refresh fails, an already cached `kid` is accepted for at most `KNOWLEDGE_OPS_API_JWKS_MAX_STALE_SECONDS` or `KNOWLEDGE_OPS_MCP_JWKS_MAX_STALE_SECONDS` beyond that TTL (300 seconds by default), then verification fails closed. Alert on any fallback and repair identity-provider reachability before the grace expires.
- Stale/conflict backlog: run or inspect the `review_scan` job, then resolve evidence through the governed review queue.
- Refresh age/failure: inspect retry count, terminal error summary, worker heartbeat, and source health. Re-enable a connector only after its external authorization contract is verified.
- Deletion backlog: distinguish local projection failures from source-owner outbox tasks. Local projections must converge. External pending/failed tasks require the owning source operator and an explicitly registered deletion adapter.
- Source health: disabled means fail-closed configuration; degraded or failed means an enabled adapter attempt did not complete.

## Backup And Restore

Backup archives contain sensitive organizational memory. Store them encrypted at rest, restrict them to the operator account, and replicate them to an approved off-host recovery location. The manifest SHA-256 values detect corruption; they do not authenticate the archive. Sign archives with an externally managed key when authenticity is required.

```bash
scripts/backup.sh /secure/off-host-staging/knowledge-ops-$(date +%Y%m%dT%H%M%S).tar.gz
scripts/restore_verify.sh /secure/off-host-staging/knowledge-ops-20260720T010000.tar.gz /empty/disposable/root
knowledge-ops reindex-wiki
```

The backup command rejects output inside the data, wiki, or OpenWiki staging roots and refuses to overwrite the configured database or its WAL sidecars even when the database is outside the data root. It creates the archive as mode `0600`. Restore refuses non-empty targets, rejects links, duplicate paths, excessive member counts, and oversized uncompressed archives, then installs mode `0700` directories and `0600` files. Verification applies all migrations, rebuilds wiki FTS, repairs markdown from canonical SQLite, checks every retained OpenWiki staging manifest against its database row and document checksums, reconciles local deletions, runs SQLite integrity checks, and reports external deletion backlog without treating recoverable source-owner work as local corruption.

Before a production restore, stop API and worker writers, preserve the damaged volume for forensics, verify the archive in a disposable volume, and then follow the platform's volume replacement procedure. The repository intentionally does not automate destructive replacement of a production volume.

## Legacy Scopes

The read rule recognises four scopes: `global`, `personal`, `restricted` and
`workspace:<id>`. A wiki row with any other scope, written by an install that
predates this model, is denied to every caller, knowledge administrators
included. Because a deletion first checks that the caller can read the row, such
a row can be neither read nor deleted through the API, and the write path refuses
to change an existing row's scope.

`knowledge-ops operations-status` lists these rows by scope under
`unsupported_scope_documents`. An empty object is the healthy state.

```bash
knowledge-ops rescope-legacy                       # report only
knowledge-ops rescope-legacy --map legal=restricted --map infrastructure=global
knowledge-ops rescope-legacy --map legal=restricted --map infrastructure=global \
  --actor ops@example.com --apply
```

Each `--map FROM=TO` names one unsupported scope and the supported scope it
becomes. Nothing is guessed: a scope that is not named stays as it is and is
reported under `unmapped_unsupported`. Without `--apply` the command prints the
plan, counts the vector points it would change, and writes nothing. If Qdrant
cannot be reached, the plan is still printed with the error in place of the
counts.

Choose the target with care, because the write path cannot change it afterwards:

- `global` makes the document readable by every reader of global documents.
- `restricted` makes it readable by administrators and by any token that holds
  `read:knowledge:restricted`. A restricted row that has no workspace binding is
  readable by every such holder on the install. A restricted wiki document
  cannot be edited or superseded, because the write path only accepts `global`
  and `personal`; it can only be read and deleted, and only an administrator may
  delete it. Use it as the step before a deletion or for an archive.

An apply sets the `scope` payload of each live document's points in the
`knowledge_ops_wiki` collection first, then updates SQLite and writes the audit
events in one transaction: one `wiki.rescope_legacy` event per document and one
`wiki.rescope_legacy.run` event for the run. If Qdrant fails part-way, SQLite is
left untouched and a `failed` run event is recorded; some points may already
carry the target scope, so run the command again to finish. The same holds if
SQLite fails after Qdrant succeeded. A retry converges on the mapping given
last. A vector point is only ever moved from the old scope, `global` or
`restricted`; a point on `personal` or `workspace:<id>` is never touched. Rows that are already tombstoned are rescoped in SQLite
but their vector points are left alone, because those points still hold the
deleted text: purge them instead. Take a backup first.

A governed deletion clears the document body, its versions and its full-text
rows, but it does not remove the document's vector points. After deleting
documents on an install that has a wiki collection in Qdrant, remove what is
left:

```bash
knowledge-ops purge-tombstoned-vectors            # counts points, deletes nothing
knowledge-ops purge-tombstoned-vectors --actor ops@example.com --apply
```

It considers only rows whose lifecycle state is `tombstoned`, and deletes, in the
`knowledge_ops_wiki` collection only, the points that belong to that row's exact
stored path: at least one of the payload keys `wikipath`, `path` and
`source_file` names it, and none of them names anything else. It does not match
path variants or document ids. The cost of being this strict is that points
indexed under a different path form, or with path keys that disagree, are left in
place; the document then shows up as tombstoned with no points. Each purged
document gets a `wiki.purge_tombstoned_vectors` audit event.

One case is not covered. When a deleted path is published again by a receiver,
the tombstoned row is archived under another path and the live document takes
the original one. The purge then finds nothing for the archived row, and any old
vector points still sit under the live path, mixed with the new document's.
They stay searchable until that path is reindexed. Reindex it, or run the purge
before the path is published again.

## Identity Ownership

For OIDC callers, stable token `sub` is the authoritative personal owner. An
email is an additional legacy alias only when the signed claim contains the
boolean `email_verified: true`; `preferred_username` is never an OIDC ownership
alias. On the first authenticated request, schema v3 transactionally migrates
native personal wiki and file-index rows from that verified legacy email owner
to the stable subject. The durable receipt and audit row retain only an email
digest. Inventory federated source-owned records separately before changing
identity-provider mappings; do not preserve access by adding mutable username
aliases. Brigade-owned identity aliases follow the broker's separate
trusted-claim contract.

## External Blockers

- Identity provider: provision the scraper/service principal and rotate its token outside Git.
- Source owners: approve delete semantics, idempotency behavior, and least-privilege credentials for each live adapter.
- Platform operator: provide encrypted off-host backup storage, archive signing if required, alert routing, retention, and restore-drill scheduling.
- Connector owner: implement and review explicit adapter registration. Merely adding a URL or credential environment variable does not enable execution.
