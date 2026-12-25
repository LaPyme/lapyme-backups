# La Pyme Backups

This public repository runs off-platform disaster-recovery backups for the La
Pyme production database and its files, in Supabase Storage and Amazon S3. Backup data and production
configuration never belong in the repository or public workflow logs.

Supabase Point-in-Time Recovery (PITR) is the primary short-window recovery
system. Supabase does not run a separate Daily Backups product while PITR is
enabled. These workflows provide an independent copy, longer database history,
and a portable restore path outside the Supabase control plane.

## Current strategy

| Data | Frequency | Destination | Retention/behavior |
| --- | --- | --- | --- |
| PostgreSQL | Daily at 03:00 Argentina | R2 `db/daily/` | Latest 35 dumps |
| PostgreSQL rehearsal | Manual run with `rehearsal` | R2 `db/rehearsal/` | No retention |
| PostgreSQL monthly archive | First successful daily run each UTC month | R2 `db/monthly/` | Latest 12 dumps |
| Files in Supabase Storage and S3 | Daily after the database backup | R2 `storage/v1/` | Incremental, content-addressed, non-deleting |
| Database freshness check | Daily at 05:00 Argentina | Reads the list of R2 `db/daily/` | Slack alert when there is no good copy from today |
| Database restore check | Monthly | Disposable Postgres container | Full restore plus structural validation |

The previous `db/4h/` prefix is intentionally not read or deleted by the new
workflows. Remove it only after the new daily backup, monthly archive, and
restore check have all succeeded and an operator has explicitly approved that
cleanup.

## Two databases

The database moves from Supabase to PlanetScale. A private repository backs up
PlanetScale, from our own server, into the same R2 folders, with the same names,
checksums and retention:

- `backup_YYYYMMDDTHHMMSSZ.dump`, a custom-format dump. The time is UTC, at the
  start of the dump.
- `backup_YYYYMMDDTHHMMSSZ.dump.sha256`, the output of `sha256sum`. It is
  uploaded last, so a dump without it is incomplete.

The repository variable `SUPABASE_DATABASE_BACKUP` turns off the scheduled
Supabase backup when it is `false`. **Not set means on.** A manual run always
works. Both backups must not stay on after the switch: they would share the 35
daily copies.

A dump holds the name of its database, and the restore check reads it: `postgres`
is Supabase and `lapyme` is PlanetScale. Supabase copies stay in `db/monthly/`
for up to 12 months and must still restore.

## Workflows

- `.github/workflows/main.yml` creates the daily logical PostgreSQL dump,
  validates the custom archive, uploads it to R2 with up to four attempts per
  file, preserves the first successful dump of each month, and applies
  count-based retention. Its `keepalive` job
  re-enables every scheduled workflow every day, also when the database backup
  is off: GitHub disables schedules
  in a public repository after 60 days without commits, which stopped every
  backup between 2026-09-19 and 2026-10-24. Set `skip_retention` when manually
  creating a backup for a restore test without expiring any existing copies. Set
  `rehearsal` to save it in `db/rehearsal/`, without the monthly copy or the
  retention.
- `.github/workflows/freshness.yml` fails when the newest file in `db/daily/` is
  more than 6 hours old by the time in its name, is smaller than half of the
  previous one, or has no checksum. Its `alert` job posts once to the Slack alerts
  channel. It watches the backups of both databases. A manual run accepts a file
  of up to 26 hours, or of the `max_age_hours` that you give it, so it can run at
  any hour without a false alert.
- `.github/workflows/storage.yml` incrementally backs up the `documents`,
  `imports`, `import-uploads`, `public_assets`, and `agip-padron-archives`
  buckets from both Supabase and S3. See [Two providers](#two-providers). Source
  listings use the S3 listing's LastModified and skip content types, so rclone
  does not send one HEAD request per object. When the backup fails or times out,
  its `alert` job posts a link to the run in the Slack alerts channel.
- `.github/workflows/restore-check.yml` fails when the newest daily dump is
  older than 36 hours, downloads it, verifies its SHA-256 checksum, restores it
  into the matching Postgres image, and checks that the application schema is
  present and non-empty. Set `backup_key` on a manual run to check an exact dump,
  such as `db/monthly/backup_YYYYMMDDTHHMMSSZ.dump`. It accepts `db/daily/`,
  `db/monthly/` and `db/rehearsal/`; a filename alone is a daily dump. The check
  logs the filename after it verifies the checksum. A failed restore lists failing schema
  objects. The workflow does not print row values.
  Roles are cluster-wide and not in the dump, so before restoring it creates,
  without login rights, every role the dump's policies name that the image
  lacks (today `support_storage_readonly`). A real restore needs the same roles
  created first.
- `.github/workflows/ci.yml` runs public, secret-free tests for pull requests and
  changes to `main`. They restore a dump of each database, so they need Docker.

## Required GitHub environment and secrets

Create a GitHub Actions environment named `production-backups`, restrict it to
the protected `main` branch, and store all production values as environment
secrets. Never commit real endpoints, project references, bucket names, access
keys, database URLs, or example values copied from production.

Database and R2 secrets:

- `BACKUP_DATABASE_URL`
- `R2_ACCESS_KEY_ID`
- `R2_SECRET_ACCESS_KEY`
- `R2_ENDPOINT`
- `R2_BUCKET`

Additional Supabase Storage secrets:

- `SUPABASE_STORAGE_ENDPOINT`
- `SUPABASE_STORAGE_REGION`
- `SUPABASE_STORAGE_ACCESS_KEY_ID`
- `SUPABASE_STORAGE_SECRET_ACCESS_KEY`

Generate the Supabase Storage credentials from **Storage -> Configuration ->
S3** in the Supabase dashboard. Use the direct Storage endpoint supplied there.
These S3 credentials bypass RLS and have access to every Storage bucket, so use
a dedicated key pair and keep it exclusively in the GitHub environment.

Additional S3 secrets, for a dedicated AWS user that can only list and read the
five buckets:

- `AWS_STORAGE_REGION`
- `AWS_STORAGE_ACCESS_KEY_ID`
- `AWS_STORAGE_SECRET_ACCESS_KEY`
- `AWS_STORAGE_BUCKETS`: a JSON object that maps each of our bucket names to its
  S3 bucket, such as `{"documents":"example-documents","imports":"example-imports"}`
  with all five names. The workflow stops if one is missing, and masks each S3
  name in the log.

`SLACK_ALERTS_WEBHOOK` is the incoming webhook of the Slack alerts channel.

The workflow stops when any of these secrets is missing, so add them before you
merge a change that needs a new one.

Scope the R2 credentials to this backup bucket only. The workflows need object
list, read, write, and delete access because they compare incremental state,
perform restore checks, and expire database archives.

## Database connection

Use a dedicated backup connection string from Supabase:

- Prefer the Session pooler connection string on port `5432`.
- Do not use the application's transaction pooler connection.
- Do not use the direct connection string if the GitHub runner cannot use IPv6.

The dump uses PostgreSQL's custom format with compression and excludes the
reconstructible `public.iibb_padron_rates` table data. Compression reduces the
R2 object size but happens after database egress. Update both pinned Postgres
image digests deliberately whenever the production Supabase Postgres build is
upgraded.

## Two providers

Files move from Supabase Storage to S3 one bucket at a time, so the backup reads
both providers for every bucket:

- R2 keys and the manifest use our bucket names (`documents`, `public_assets`,
  and so on) for both providers. A restore does not depend on where a file was.
- When both have a file at the same path, the S3 file is backed up, because the
  app reads S3 first.
- A file that moves to S3 with the same content is not uploaded to R2 again.
  If the manifest has its MD5, it is not downloaded either. Files uploaded in
  parts have no MD5, and manifest entries from before this change gain one on
  their first run.
- The run fails when either provider cannot be read. It never treats an
  unreadable bucket as an empty one.
- It skips temporary copies: `pending-uploads/` in `documents` and
  `_storage-copy/` in `imports`.

After each bucket, the job picks one random file from each provider, downloads
its copy from R2 and compares its SHA-256 with the provider's file. An empty
bucket passes. If the file changed after the listing, it tries another one,
and logs a warning if all of them changed.

## Storage backup privacy and recovery model

Storage paths can contain organization identifiers and original filenames. The
incremental backup therefore does not reproduce source paths in R2 object keys.
For every new or changed source object it:

1. downloads the object in a bounded batch without logging its path;
2. hashes both its source path and contents;
3. uploads the bytes under a content-addressed R2 key containing hashes only;
4. checkpoints the original path-to-object mapping in a private, compressed,
   SHA-256-addressed manifest in R2 after every completed batch.

The checkpoints are append-only and make interrupted or timed-out runs resume
from their latest completed batch. Unchanged content is not transferred again.
Source deletions and overwrites do not destroy earlier R2 content. Routine
workflow output contains phase durations, bucket-level checkpoint percentages
and final status only; archive sizes, object counts, customer paths, and byte
totals remain private. Command failures are represented by a redacted reference
rather than raw tool output.

The Storage archive is append-only and does not currently garbage-collect old
content versions. Add a reviewed retention/erasure process before treating it
as a permanent legal archive.

## R2 bucket locks

Configure bucket locks in the Cloudflare dashboard, not from GitHub Actions.
Keeping the administrative Cloudflare token out of this public repository's
workflows prevents a compromised workflow from weakening its own retention.

Recommended rules:

| Prefix | Minimum lock |
| --- | --- |
| `db/daily/` | 30 days |
| `db/monthly/` | 330 days |
| `storage/v1/` | 365 days |

The database workflow retains slightly longer than each minimum lock, allowing
the oldest object to become deletable before count-based cleanup runs. Bucket
locks take precedence over deletion requests.

## Public repository safety

- Backup workflows run only on schedules or explicit manual dispatches, never
  on pull requests.
- Pull-request CI receives no production secrets.
- Third-party Actions and container images are pinned by immutable digests or
  commit SHAs.
- The rclone binary is version-pinned and SHA-256-verified before execution.
- Derived database and endpoint hostnames are explicitly masked.
- Raw `pg_dump`, `pg_restore`, and rclone errors are suppressed because they can
  contain production identifiers or customer object paths.
- Protect `main` with required pull-request review and do not allow unreviewed
  workflow changes to reach the environment secrets.

## Operational checks

After configuring the new secrets and R2 locks:

1. Run **Database Backup** manually and verify a new object under `db/daily/`.
2. Run **Storage Backup** manually and require a `Storage backup verified` line
   for each of the five buckets. The first run transfers the existing
   objects; later runs reuse unchanged content without publishing inventory
   metrics.
3. Run **Database Restore Check** manually and require the full restore to pass.
4. Confirm the next scheduled daily runs succeed before considering cleanup of
   legacy `db/4h/` objects.
