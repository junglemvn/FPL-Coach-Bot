# Rehearse capture refresh on GitHub Actions

The [Staging capture refresh workflow](../.github/workflows/staging-capture-refresh.yml)
starts from the latest committed capture in staging PostgreSQL. It restores the
matching archive from private Supabase Storage, collects a new FPL capture, and
stores the new archive before committing the capture to staging PostgreSQL.
The workflow runs manually and receives no production credentials.

## Prepare staging

1. Use a staging database with the FPL migrations, a committed baseline capture
   from the current season, and the existing staged `fpl_refresh` login. That
   login needs the base grants for current football tables and capture receipts,
   plus the [incremental grants](../config/fpl_refresh_incremental_grants.sql)
   for coverage, incremental receipts, and revisions. In the staging dashboard
   choose **Connect → Session pooler**. Use its host and the username
   `fpl_refresh.<project-ref>`, URL-encode the refresh login password, and include
   `sslmode=require` and `connect_timeout=10` in the connection string.
   Keep other staging writers paused during the rehearsal.
   [Supabase connection guide](https://supabase.com/docs/guides/database/connecting-to-postgres)
2. Create a **private** staging bucket, for example `fpl-captures-staging`.
   Allow `application/zip` if you restrict file types. The refresh wrapper
   accepts archives up to 6 MiB (6,291,456 bytes). Set the bucket limit high
   enough for the baseline and subsequent archives within that cap.
3. In staging Supabase Auth, create a dedicated password-authenticated user
   with a confirmed email. Copy its UUID. Add the two policies below in the
   staging SQL Editor after replacing the example bucket and UUID. Check
   existing policies for broader grants to authenticated users. [Storage access
   control](https://supabase.com/docs/guides/storage/security/access-control)

```sql
create policy "FPL staging worker reads capture archives"
on storage.objects for select to authenticated
using (
    bucket_id = 'fpl-captures-staging'
    and (select auth.uid()) = '00000000-0000-0000-0000-000000000000'::uuid
    and name ~ '^[0-9]{4}_[0-9]{4}/[0-9]{8}T[0-9]{12}Z(_[a-z0-9]+)?[.]zip$'
);

create policy "FPL staging worker inserts capture archives"
on storage.objects for insert to authenticated
with check (
    bucket_id = 'fpl-captures-staging'
    and (select auth.uid()) = '00000000-0000-0000-0000-000000000000'::uuid
    and name ~ '^[0-9]{4}_[0-9]{4}/[0-9]{8}T[0-9]{12}Z(_[a-z0-9]+)?[.]zip$'
);
```

4. In the GitHub repository, open **Settings → Environments** and create
   `fpl-staging`. Set **Deployment branches and tags** to **Selected branches
   and tags** and add only the branch `main`. Save the following values in
   that environment. [GitHub environment settings](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)

| Name | GitHub entry | Value |
| --- | --- | --- |
| `DATABASE_URL` | Secret | TLS connection string for the staging refresh login |
| `FPL_SUPABASE_URL` | Secret | Staging Supabase project URL |
| `FPL_SUPABASE_PUBLISHABLE_KEY` | Secret | Staging publishable key or legacy anon key |
| `FPL_CAPTURE_BUCKET` | Variable | Private staging capture bucket name |
| `FPL_STORAGE_EMAIL` | Secret | Confirmed email of the dedicated Auth user |
| `FPL_STORAGE_PASSWORD` | Secret | Password of the dedicated Auth user |

The Auth user's policy grants read and insert access to capture archives in the
staging bucket. Use the publishable or legacy anon key for signing in as that
user. Supabase S3 access keys and privileged project API keys bypass Storage
RLS. [Supabase S3 authentication](https://supabase.com/docs/guides/storage/s3/authentication)

## Seed the baseline in the browser

In the staging Supabase SQL Editor, run this read-only query. It selects the same
baseline as the refresh worker.

```sql
select capture_id, started_at
from public.collection_runs
where season = '2026_2027'
order by started_at desc, capture_id desc
limit 1;
```

Use the ZIP prepared for that exact capture ID, named `<capture_id>.zip`.
It should have `manifest.json` and the other capture files at the archive
root, with paths such as `event/13/live.json` preserved. In **Storage →
Files**, open the private capture bucket, create the `2026_2027` folder,
and upload the ZIP into it. Check the object key is
`2026_2027/<capture_id>.zip` and the ZIP is at most 6 MiB.

If you have the raw directory and need to prepare the ZIP, run this from the
deployment checkout with the locked runtime installed. Replace the sample
path with the local directory for the capture ID returned by the query.
The command validates the capture and prints the path of the ZIP it created
in a temporary directory.

```sh
python - /path/to/data/raw/fpl_api/2026_2027/CAPTURE_ID <<'PYTHON'
from pathlib import Path
import sys
from tempfile import mkdtemp

from src.cloud_refresh import pack_capture

batch = Path(sys.argv[1])
archive = Path(mkdtemp(prefix="fpl-capture-")) / f"{batch.name}.zip"
archive.write_bytes(pack_capture(batch))
print(archive)
PYTHON
```

As an alternative to the browser upload, load the six staging environment
values from your local secret manager and run `python -m src.cloud_refresh
--seed` from a deployment checkout that has the raw baseline under
`data/raw/fpl_api/<season>/<capture_id>/`. The seed command reads the current
baseline ID from staging PostgreSQL and uploads its ZIP to private Storage.
Keep the baseline and its ancestors in your private backup for forecast replay.

## Run twice

1. Once the workflow is on `main`, open **Actions → Staging capture refresh →
   Run workflow**. Confirm the run started from the seeded capture and finished
   successfully. Confirm that the new capture ID has both a committed staging
   database record and its private ZIP archive.
2. Start a second manual run. It must start from the first run's committed
   capture on a fresh hosted runner and produce a second committed capture with
   its own private archive. Compare the capture IDs against PostgreSQL and
   Storage. Keep archive contents, database contents, and credentials out of
   public GitHub logs. [Manual workflow runs](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)

An upload failure prevents the database import. If the database rejects a
capture after the upload, a ZIP may remain without a committed receipt. The next
run selects its baseline from PostgreSQL and ignores uncommitted archives.

After both runs pass, review their duration and timing relative to FPL
deadlines. A proposed staging schedule is `0 5 * * *` (05:00 UTC, 10:00
Almaty). Add it in a separate change and keep `workflow_dispatch` for
recovery. Verify a scheduled run in staging before changing the production
refresh cadence. [GitHub scheduled workflow events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
