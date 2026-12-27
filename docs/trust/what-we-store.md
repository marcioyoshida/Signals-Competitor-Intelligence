# What we store

Where Onça's data lives, in what form, for how long. All storage is inside a single
AWS account (`us-east-1`), no third-party data processor other than AWS and the
Bedrock foundation models used for synthesis.

## Storage inventory

| Store | Contents | Where | Retention |
| --- | --- | --- | --- |
| Raw corpus | Source documents/records (news metadata only — headline/publisher/date/link, never article body; regulator filings; registry snapshots) | S3 `onca-raw-*` | **395 days** — an explicit lifecycle rule (`infra/harden_buckets.sh`), one YoY cycle plus margin |
| Knowledge Base | Vector-indexed, citable chunks of the raw corpus | S3 Vectors + Bedrock KB | Not independently lifecycled; bounded by the raw corpus's 395-day horizon |
| Digests / narratives / feed output | Synthesized narratives, `feed.json`, framework outputs | S3 `onca-digests-*` | **No expiration, by design** — explicitly excluded from the raw-bucket lifecycle rule; this is the analytical memory |
| Entities registry | Curated per-entity record: identity, aliases, industry, ownership, classification, provenance | DynamoDB `OncaEntitiesTable` | No TTL. PITR + deletion protection enabled. Kept indefinitely — this is the commercial asset (ADR 002) |
| Curation log | Append-only journal of every registry mutation | DynamoDB `OncaCurationLog` | No TTL. PITR + deletion protection. Append-only, kept indefinitely — it *is* the audit trail (ADR 018) |
| Tenant entitlement | `{tenant_id: tier, modules[]}` | DynamoDB `OncaTenantConfig` | No TTL. PITR + deletion protection. Defines the per-tenant read boundary (ADR 016) |
| Decision log & engagement telemetry | Officer and board decisions and card-level engagement events. Each carries the verified `tenant` and a device CLASS (phone/tablet/desktop — never a user agent). Since #425 a decision also keeps its review date (90 days), the question a person asked and the cited public sources (name, date, link — never the source text). Since #447 it may keep up to 8 premises: the text, what each one watches (a company, rule or indicator id), who wrote it, and a baseline of one-way hashes of the evidence that existed when it was saved (an indicator's value for indicators). It also keeps the public events that later changed those grounds (date, title, link) and when someone reviewed them | Items inside `OncaEntitiesTable` — **not** separate tables. A client reads its decisions only through the sparse `decisions_by_tenant` index (#424) | No TTL; inherits the entities table's retention. See gap 2 |
| Board runs (#322) | A board brief: the question, the five boards' responses, options, dissents, cited facts | DynamoDB `OncaBoardRuns`, partition = tenant | **90 days** (TTL `expires_at`). A decision taken on a run outlives it: the register keeps the decision, the question and the sources, and says the brief has expired (#344 decides longer retention per contract) |
| Decision exports (#425) | One journal row per PDF/CSV export: export id, content SHA-256, decision ids, scope, and a member code (never the login id) | `OncaCurationLog` (`DECISIONS#<tenant>` or `DECISION#<id>`) | Kept with the curation log |
| Board meetings (#437) | Per company account: the board's meeting dates (up to 8 ahead, the last 12 past) and, for each, the board brief run started for it or why it wasn't (plan, model). Setting the dates and starting each pack are journaled | DynamoDB `OncaTenantConfig` (the account's row); journal in `OncaCurationLog` (`MEETINGS#<tenant>`) | Kept with the account's configuration; the briefs follow the board-run retention |
| Board roles (#426) and last visit (#437) | Per account and person: role (membro, secretaria, administrador; company accounts only), first and last visit, who set the role and when, and — for administradores to see — the verified contact e-mail. For *Desde a sua última visita*: the time of the current and previous visit and two snapshots of the cards the person had, as hashed card ids with each card's fact date and a hash of its state (no titles). A decision also keeps the role of whoever recorded it and its responsible seat. Role changes and seat handovers are journaled with member codes (never the login id or e-mail) | DynamoDB `OncaTenantMembers` (partition = tenant); journal in `OncaCurationLog` (`MEMBERS#<tenant>`, `DECISION#<id>`) | The member row is deleted with the person's account; the last administrador cannot delete theirs until someone else holds the role. Journal rows are kept with the curation log |
| Dashboard site | Built static site + `feed.json` copies | S3 (CloudFront origin) | Rebuilt on every deploy, public-access-blocked, TLS-enforced |
| Identity | Login accounts, `custom:tenant`/`custom:tier` claims | Amazon Cognito | Retained across stack updates. No password ever touches Onça code — Cognito Hosted-UI/PKCE |
| Push subscriptions (#167) | Per device: push-service endpoint URL, user id, tenant, officer, alert-type prefs, ids of already-notified events, per-day send/delivered/opened counters. **No finding content** | DynamoDB `OncaPushTable` | Until the user disables alerts, logs out, loses entitlement, or the push service reports the endpoint gone (then pruned) |
| On the officer's phone (#162/#164) | App shell (no data); the user's own last-loaded scoped feed (offline copy, keyed by user); a session marker (user id + last activity, no token); per-user "last visit" per officer | Browser Cache Storage / `localStorage` on the device | Replaced on every load; wiped on logout or when the server ends the session (idle limit, remote sign-out). The refresh token is an HttpOnly cookie on `/api/session`, never readable by script |

## Backup / recovery posture

Point-in-time recovery (PITR) + deletion protection are enabled on the three tables
whose loss would be unrecoverable through application logic alone: the entities
registry, tenant entitlement, and curation log. A real restore drill (not just "PITR:
enabled") was run and recorded in [backup-restore-drill.md](backup-restore-drill.md):
a live restore completed in ~4.5 minutes with a verified exact key-set match. The
ingest dedup/state table has no PITR — it holds only recomputable operational state,
not customer data.

## Region & data residency

Everything lives in AWS `us-east-1`. The **Sovereign / in-account** delivery plane
deploys the same stack directly into the customer's own AWS account and region of
choice — for a buyer with a data-residency requirement, this is the plane to use, not
the shared SaaS one.

## What we do not store

- No full article bodies — metadata + link only (see
  [sources-and-licensing](sources-and-licensing.md)).
- No full CPF, no full personal identifying documents — see
  [lgpd-posture](lgpd-posture.md).
- No customer payment data — Onça's own stores never touch card data.
- No passwords — authentication is Cognito Hosted-UI/PKCE.

## Honest gaps — do not paper over these on the call

1. **No time-based retention on most DynamoDB stores.** Only board runs expire (90
   days, TTL). The entities registry, curation log, tenant config, decision log and
   engagement telemetry are retained indefinitely by default, not by a stated
   policy. Account deletion (#251) removes the person's own rows; there is no
   time-based purge.
2. **Decision log and engagement telemetry are not separate, more restrictively
   controlled tables** — they are items co-located in `OncaEntitiesTable`. Each row
   stores its `tenant`, and a client's reads (the feed and the decision register)
   go only through the `decisions_by_tenant` index, with a second check on the row's
   tenant. Onça's own pipeline (feed builder, decision metrics) still scans the
   table, so isolation from Onça's operators is by process, not by table.
3. **Access-log buckets (CloudFront + S3 server access logs) have no lifecycle
   rule** — they accumulate indefinitely, unlike the raw corpus's deliberate
   395-day expiry.

## Verify this yourself

- `grep -n "s3.Bucket(\|dynamodb.Table(\|point_in_time_recovery\|deletion_protection" infra/app.py`
- `infra/harden_buckets.sh` — the raw-bucket 395-day lifecycle rule.
- `src/synth/decision_log.py`, `src/synth/engagement_log.py` — storage location, the `tenant` key and the lack of a TTL.
- `src/dashboard/decisions_register.py` — `EXPORT_FIELDS`, the allow-list of what a decision export may carry.
- [auth-and-isolation](auth-and-isolation.md) — the operational backup posture and the read boundary.
