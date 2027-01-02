# La Pyme Backups

This public repository has the code that backs up La Pyme's files from Amazon S3
to Cloudflare R2, outside the production platform. It also checks and restores
the backups of the production database, which a private repository makes. Another
private repository runs these workflows on a schedule, so the logs are private.
Backup data and production configuration never belong in the repository or public
workflow logs.

## Current strategy

| Data | Frequency | Destination | Retention/behavior |
| --- | --- | --- | --- |
| PostgreSQL | Daily, by the private repository | R2 `db/daily/` | Latest 35 dumps |
| PostgreSQL rehearsal | Manual, by the private repository | R2 `db/rehearsal/` | No retention |
| PostgreSQL monthly archive | First complete copy of each UTC month, by the private repository | R2 `db/monthly/` | Latest 12 dumps |
| Files in S3 | Daily at 04:30 Argentina | R2 `storage/v1/` | Incremental, content-addressed, non-deleting |
| Database freshness check | Daily at 05:00 Argentina | Reads the list of R2 `db/daily/` | Slack alert when there is no good copy from today |
| Database restore check | Monthly | Disposable Postgres container | Full restore plus structural validation |

The workflows do not read or delete the old `db/4h/` prefix. Remove it only after
an operator has explicitly approved that cleanup.

## Database backups

The production database is in PlanetScale. A private repository backs it up from
our own server and expires old copies. This repository only reads them, so both
must agree on the folders, the names and the checksum file:

- `backup_YYYYMMDDTHHMMSSZ.dump`, a custom-format dump. The time is UTC, at the
  start of the dump.
- `backup_YYYYMMDDTHHMMSSZ.dump.sha256`, the output of `sha256sum`. It is
  uploaded last, so a dump without it is incomplete.

Until December 2026 the database was in Supabase, and this repository backed it
up into the same folders. A dump holds the name of its database, and the restore
check reads it: `postgres` is Supabase and `lapyme` is PlanetScale. The Supabase
copies that remain must still restore.

## Workflows

None of them has a schedule here: the private repository that calls them has the
schedules. GitHub also disables schedules in a public repository after 60 days
without commits, which stopped every backup between 2026-09-19 and 2026-10-24.

- `.github/workflows/freshness.yml` fails when the newest file in `db/daily/` is
  more than 6 hours old by the time in its name, is smaller than half of the
  previous one, or has no checksum. Its `alert` job posts once to the Slack alerts
  channel. A manual run accepts a file of up to 26 hours, or of the
  `max_age_hours` that you give it, so it can run at any hour without a false
  alert.
- `.github/workflows/storage.yml` incrementally backs up the `documents`,
  `imports`, `import-uploads`, `public_assets`, and `agip-padron-archives`
  buckets from S3. See [File source](#file-source). Source listings use the S3
  listing's LastModified and skip content types, so rclone does not send one
  HEAD request per object. When the backup fails or times out, its `alert` job
  posts a link to the run in the Slack alerts channel.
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

## Run it from a private repository

The logs of a public repository are public. To keep them private, call the three
production workflows from a private repository of the same organization, with its
own schedules and its own `production-backups` environment:

```yaml
jobs:
  backup:
    uses: LaPyme/lapyme-backups/.github/workflows/storage.yml@main
    secrets: inherit
```

The run, its logs, its secrets and its GitHub Actions minutes then belong to the
private repository, and the code stays here. `freshness.yml` takes
`max_age_hours` and `restore-check.yml` takes `backup_key`. An empty value means
the same as in a scheduled run.

## Required GitHub environment and secrets

In the private repository, create a GitHub Actions environment named
`production-backups`, restrict it to the `main` branch, and store all production
values as environment secrets. Never commit real endpoints, project references, bucket names, access
keys, database URLs, or example values copied from production.

R2 secrets:

- `R2_ACCESS_KEY_ID`
- `R2_SECRET_ACCESS_KEY`
- `R2_ENDPOINT`
- `R2_BUCKET`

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
list, read and write access because they compare incremental state and perform
restore checks. They delete nothing.

Update both pinned Postgres images in `restore-check.yml` deliberately: the
Postgres one when PlanetScale moves to a newer release, and the Supabase one only
if an old copy stops restoring.

## File source

The backup reads the five buckets only from Amazon S3:

- R2 keys and the manifest use our bucket names (`documents`, `public_assets`,
  and so on), not the S3 names. Copies made when the files were in Supabase
  Storage have the same keys, so they are reused and a restore does not depend
  on where a file was.
- A file with the same size and MD5 as its manifest entry is not downloaded or
  uploaded again. Files uploaded in parts have no MD5, so their date decides.
- A file that disappears from S3 leaves the next manifest, but its copy and the
  earlier manifests stay in R2.
- The run fails when a bucket cannot be read. It never treats an unreadable
  bucket as an empty one.
- It skips temporary copies: `pending-uploads/` in `documents` and
  `_storage-copy/` in `imports`.

After each bucket, the job picks one random file, downloads its copy from R2 and
compares its SHA-256 with the file in S3. An empty bucket passes. If the file
changed after the listing, it tries another one, and logs a warning if all of
them changed.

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

The private database backup retains slightly longer than each minimum lock, allowing
the oldest object to become deletable before count-based cleanup runs. Bucket
locks take precedence over deletion requests.

## Public repository safety

- Backup workflows never run on pull requests, and here they have no schedule. A
  repository that calls them may use only schedules and manual dispatches.
- Pull-request CI receives no production secrets.
- Third-party Actions and container images are pinned by immutable digests or
  commit SHAs.
- The rclone binary is version-pinned and SHA-256-verified before execution.
- Derived endpoint hostnames are explicitly masked.
- Raw `pg_restore` and rclone errors are suppressed because they can
  contain production identifiers or customer object paths.
- Protect `main` with required pull-request review and do not allow unreviewed
  workflow changes to reach the environment secrets.

## Operational checks

After configuring the new secrets and R2 locks, in the private repository:

1. Run **Storage Backup** manually and require a `Storage backup verified` line
   for each of the five buckets. The first run transfers the existing
   objects; later runs reuse unchanged content without publishing inventory
   metrics.
2. Run **Database Restore Check** manually and require the full restore to pass.
3. Confirm the next scheduled daily runs succeed.
