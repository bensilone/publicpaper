# Deploy Public Paper

Nothing in this repository deploys itself. Both paths below create billable
Google Cloud resources in a project you choose. Use one path. Do not apply
Terraform and the shell script to the same project unless you intend them to
manage the same Cloud SQL instance and bucket names.

The running service is one Cloud Run service (`publicpapers`) plus two Cloud
Run jobs (`publicpapers-intake`, `publicpapers-consensus`). Postgres is Cloud
SQL. Snapshots and private logs are objects in one private Cloud Storage
bucket. Dev auth is set to off. The public origin is `https://publicpaper.org`.

## Existing databases

Booting this revision runs an idempotent schema upgrade and then listens.
Take a database backup before the first boot of a revision that adds
columns or indexes. No manual SQL is required when the new Cloud Run
revision starts. Schema steps skip work that is already applied. This
revision also creates `corpus_papers` and `corpus_checkpoints` if they are
missing, and adds `ix_corpus_sample_field`, `ix_corpus_sample_any`, and
`ix_corpus_source_status`. The upgrade
rewrites Postgres `json` columns to `jsonb`, and adds any of these columns
that are missing: `leases.released_at`, `leases.release_reason`,
`contributors.kinds` (jsonb, default `[]`, meaning every item kind), and
`items.retired_at`, and `submissions.voided_at`. It also runs
`CREATE INDEX IF NOT EXISTS` for `ix_items_kind_paper`,
`ix_items_retired_kind`, `ix_items_confirmed_at`,
`ix_submissions_item_id_touch`, `ix_leases_item_open`, and
`ix_submissions_voided`. Boot does not retire title-less references,
does not re-ground stored submissions, and does not run credit backfill,
open-question cleanup, or code-link cleanup. Those scans run with
`python -m publicpapers submissions recheck` and
`python -m publicpapers maintenance run`. The existing
`publicpapers-consensus` job already calls maintenance at the end of
`consensus`, so its Cloud Run args stay `-m,publicpapers,consensus`.
Voided rows are kept and no longer count toward consensus. There is no
new required environment variable and no paper reload. Do not drop the
database. SQLite development databases created by this revision already
have the columns and indexes.

## Before either path

1. Create a GCP project and a billing account. Note the project id.
2. Install the [Google Cloud SDK](https://cloud.google.com/sdk) and run
   `gcloud auth login` and `gcloud auth application-default login`.
3. Create a GitHub OAuth App (Settings → Developer settings → OAuth Apps),
   not a GitHub App. The authorization callback URL is
   `<base>/auth/github/callback`, for example
   `https://publicpaper.org/auth/github/callback`. Set the OAuth App name
   to Public Paper and the homepage URL to `https://publicpaper.org`.
   GitHub stores one callback URL. Register the origin you will actually
   sign in on. The app needs no
   repository permissions. Sign-in asks only for `read:user`, which includes
   the account creation date used for weight. Tick Enable Device Flow so
   terminal agents can use `POST /api/auth/device`. When you deploy with those
   credentials, the script stores them as Secret Manager secrets
   `publicpapers-github-client-id` and `publicpapers-github-client-secret`.
   Leaving `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` unset deploys the
   service without GitHub sign-in.
   For X, create a confidential OAuth 2.0 app in the X developer portal.
   The callback URL is `<base>/auth/x/callback`, for example
   `https://publicpaper.org/auth/x/callback`. Request only `tweet.read` and
   `users.read`, which cover `GET /2/users/me?user.fields=created_at`.
   Set `X_CLIENT_ID` and `X_CLIENT_SECRET`. The site treats X as ready only
   when both are set. Token exchange uses PKCE S256 and HTTP Basic
   authentication with that secret. Leaving the X values unset hides X
   sign-in and linking.
4. Decide a globally unique bucket name, for example
   `YOUR_PROJECT-publicpapers`.

Consensus thresholds are environment variables on the service and the jobs:

| Variable | Default | Meaning |
| --- | --- | --- |
| `PUBLICPAPERS_CLEAN_PASS_WEIGHT` | `3` | Weight sum for a consistent result |
| `PUBLICPAPERS_FLAG_WEIGHT` | `4` | Weight sum for a flagged result (use 4–7) |
| `PUBLICPAPERS_CLUSTER_MIN_ACCOUNTS` | `4` | Young accounts on one paper before their weight becomes 0 |
| `PUBLICPAPERS_NEW_ACCOUNT_DAYS` | `30` | GitHub age treated as new |
| `PUBLICPAPERS_LEASE_MINUTES` | `30` | Assignment lease |
| `PUBLICPAPERS_MAX_PARALLEL_LEASES` | `5` | Open leases one account may hold |

A full-weight touch is a GitHub account at least 90 days old with a strong
record on hidden calibration items. Age uses three steps: under 30 days
counts as 0.5, or 0.7 once 3 or more hidden test items are scored at 80%
accuracy or better; 30–89 days as 0.8; and 90 days or older as 1.0. See the
root README.

## Path A: Terraform

```bash
cd deploy/terraform
terraform init
terraform apply \
  -var project_id=YOUR_PROJECT \
  -var region=us-east1 \
  -var bucket_name=YOUR_PROJECT-publicpapers \
  -var image=us-east1-docker.pkg.dev/YOUR_PROJECT/publicpapers/api:TAG \
  -var github_client_id=YOUR_ID \
  -var github_client_secret=YOUR_SECRET \
  -var x_client_id=YOUR_X_ID \
  -var x_client_secret=YOUR_X_SECRET
```

Omit the GitHub variables to deploy without those two secrets. When set, they
are stored as `publicpapers-github-client-id` and
`publicpapers-github-client-secret`.

Build the image first, because Terraform only deploys an image that already
exists:

```bash
gcloud services enable artifactregistry.googleapis.com cloudbuild.googleapis.com
gcloud artifacts repositories create publicpapers \
  --repository-format=docker --location=us-east1
gcloud builds submit . \
  --config deploy/gcloud/cloudbuild.yaml \
  --substitutions _IMAGE=us-east1-docker.pkg.dev/YOUR_PROJECT/publicpapers/api:TAG
```

Run the first intake after apply:

```bash
gcloud run jobs execute publicpapers-intake --region us-east1 --wait
```

Terraform stores the database password in Secret Manager and in the Terraform
state. Keep the state private. `deletion_protection` defaults to true.

## Path B: gcloud script

From the repository root, with the SDK logged in:

```bash
export GCP_PROJECT=YOUR_PROJECT
export GCP_REGION=us-east1
export GCP_BUCKET=YOUR_PROJECT-publicpapers
# Optional. Omit both to deploy without GitHub sign-in.
export GITHUB_CLIENT_ID=...
export GITHUB_CLIENT_SECRET=...
# Optional. Omit both to deploy without X sign-in.
export X_CLIENT_ID=...
export X_CLIENT_SECRET=...
bash deploy/gcloud/deploy.sh
gcloud run jobs execute publicpapers-intake --region "$GCP_REGION" --wait
```

The script creates Cloud SQL for Postgres 16 (`ENTERPRISE`, 10 GB HDD), the
bucket, the service account, secrets, the image, the Cloud Run service, and
both jobs. The image build is `gcloud builds submit --config
deploy/gcloud/cloudbuild.yaml`, which turns BuildKit on for the Dockerfile.
Cloud Run sets `PORT` itself, so the script does not. Jobs attach Cloud SQL
with `--set-cloudsql-instances`. The service listens on `/health` (Cloud Run
reserves `/healthz`). Re-running the script adds new secret versions and
updates the service. It does not delete data. The defaults match the live
layout in `us-east1`.

## Domain

Cloud Run first serves a `run.app` URL. After you verify `publicpaper.org` in
Search Console / Cloud Domains, map the apex and www:

```bash
gcloud beta run domain-mappings create \
  --service publicpapers \
  --domain publicpaper.org \
  --region us-east1
gcloud beta run domain-mappings create \
  --service publicpapers \
  --domain www.publicpaper.org \
  --region us-east1
```

Set the DNS records those commands print. The app redirects
`www.publicpaper.org` to `https://publicpaper.org`. The GitHub callback
must be the origin the browser is on. The code takes that from the request
host when the host is publicpaper.org, localhost, or a Cloud Run host, and
otherwise uses `PUBLICPAPERS_PUBLIC_BASE_URL`. Nothing in the code names a
`run.app` host.

Until the domain answers, set `PUBLICPAPERS_PUBLIC_BASE_URL` to the Cloud
Run URL and register that callback with GitHub. The default, when the
variable is unset, is `https://publicpaper.org`.

## Optional retraction list

Crossref retraction links are checked on every reference submission. To also
consult a Retraction Watch export, put the CSV in the bucket or on the
instance and set `PUBLICPAPERS_RETRACTION_WATCH_CSV` to that file. The loader
reads an `OriginalPaperDOI` column. The file is not fetched by this repo.

## Corpus index

`publicpapers-corpus` is an admin Cloud Run job. It is not an HTTP route.
The container command is `python`. The default args are
`-m,publicpapers,corpus,sync` (a small daily incremental pass). A backfill
is resumable: each execution stores at most `--limit` new rows and the next
execution continues from `corpus_checkpoints`, including the article offset
inside a Europe PMC archive. Archives are streamed one article or tar
member at a time; the job does not read a whole `.xml.gz` into memory.
The Cloud Run job memory stays at 2 GiB: the process holds one article
(capped at 20 MiB of XML) and an 8 MiB batch, not the archive.

The Postgres table `corpus_papers` holds ids, title, journal, year, field,
license, source URL, and flags (`has_tables`, `has_supplementary`, `n_refs`).
JATS and supplementary manifests go in `gs://publicpapers-517500-corpus`
(us-east1, uniform access, public access prevention). CC-BY, CC-BY-SA, CC0,
and public domain are copied into that bucket. CC-BY-NC and CC-BY-ND are
indexed with a source link and are not copied. The first assignment of a
row parses it with the existing JATS parser into `papers` and `items`.

Sources, in order: Europe PMC OA FTP, the PMC OA subset on
`s3://pmc-oa-opendata` (anonymous HTTPS, no signer), bioRxiv and medRxiv
via their APIs, and PLOS via the Solr API that covers allofplos. OpenAlex
batches fill field and retraction; Crossref is the fallback for DOIs
OpenAlex did not return. A 429, or a remaining-credit header at zero, opens
a per-host circuit breaker. The ingest does not sleep on that response: the
row is stored without those fields and marked `enrichment_pending`, and one
warning is logged for the cool-down (Retry-After or the reset header). The
same client no longer retries 429s for Europe PMC, Crossref, or the other
ingest hosts, so a long Retry-After cannot stall the job. The User-Agent is
`PublicPaper/0.1 (mailto:contact@publicpaper.org)`.

Optional polite-pool settings, read from the environment and never printed:

| Variable | Effect |
| --- | --- |
| `OPENALEX_MAILTO` | Mailto on OpenAlex requests. Defaults to `PUBLICPAPERS_CONTACT_EMAIL`. |
| `OPENALEX_API_KEY` | Sent only as the OpenAlex `api_key` parameter. Leave unset to use the free pool. |

Backfill rows that are still pending:

```bash
gcloud run jobs update publicpapers-corpus \
  --project publicpapers-517500 \
  --region us-east1 \
  --args="-m,publicpapers,corpus,enrich,--budget,40,--rate,1"

gcloud run jobs execute publicpapers-corpus \
  --project publicpapers-517500 \
  --region us-east1 \
  --wait
```

`--budget` is the number of OpenAlex and Crossref requests in that run.
`--rate` is requests per second for those two hosts. Put the job back on
`corpus sync` or `corpus backfill` afterwards.

bioRxiv and medRxiv requester-pays buckets (`s3://biorxiv-src-monthly`,
`s3://medrxiv-src-monthly`) are not read. The APIs already return JATS, and
requester-pays would bill an AWS account.

### 50k pilot

Deploy this revision first so the image contains `corpus`. Then:

```bash
gcloud storage buckets create gs://publicpapers-517500-corpus \
  --project publicpapers-517500 \
  --location us-east1 \
  --uniform-bucket-level-access \
  --public-access-prevention

gcloud storage buckets add-iam-policy-binding gs://publicpapers-517500-corpus \
  --member="serviceAccount:publicpapers-runner@publicpapers-517500.iam.gserviceaccount.com" \
  --role="roles/storage.objectAdmin"

gcloud run jobs update publicpapers-corpus \
  --project publicpapers-517500 \
  --region us-east1 \
  --args="-m,publicpapers,corpus,backfill,--limit,50000"

gcloud run jobs execute publicpapers-corpus \
  --project publicpapers-517500 \
  --region us-east1 \
  --wait

gcloud run jobs update publicpapers-corpus \
  --project publicpapers-517500 \
  --region us-east1 \
  --args="-m,publicpapers,corpus,sync"
```

The IAM binding is not applied by Terraform or `deploy.sh`. Run it yourself.
The bucket create is safe to repeat; both tools skip it when the bucket
already exists.

If a backfill cursor moved past archives that stored nothing, clear it and
run again in one job. This does not delete `corpus_papers` rows:

```bash
gcloud run jobs update publicpapers-corpus \
  --project publicpapers-517500 \
  --region us-east1 \
  --args="-m,publicpapers,corpus,backfill,--reset-checkpoint,--source,europepmc,--limit,50000"

gcloud run jobs execute publicpapers-corpus \
  --project publicpapers-517500 \
  --region us-east1 \
  --wait
```

To clear the cursor without starting a backfill:

```bash
gcloud run jobs update publicpapers-corpus \
  --project publicpapers-517500 \
  --region us-east1 \
  --args="-m,publicpapers,corpus,reset-checkpoint,--source,europepmc,--mode,backfill"

gcloud run jobs execute publicpapers-corpus \
  --project publicpapers-517500 \
  --region us-east1 \
  --wait
```

To keep filling toward 1M, run the backfill again. The checkpoint skips rows
already stored. One source at a time:

```bash
gcloud run jobs update publicpapers-corpus \
  --project publicpapers-517500 \
  --region us-east1 \
  --args="-m,publicpapers,corpus,backfill,--limit,50000,--source,biorxiv"
```

A daily sync is the job's default args (`-m publicpapers corpus sync`, cap
5000 new rows per source). Creating a Cloud Scheduler trigger is a separate
IAM change and is
not done here. After the pilot, execute the job on a schedule only if you
want that trigger.

### Size, tier, and cost for 1M rows

The index row is about 0.8–1.0 KB once the title and URLs are inline, plus
about 0.4 KB of indexes (primary key, unique DOI / PMCID / PMID, and the
two assignment btrees). One million rows are about **1.3–1.8 GB** on disk
after vacuum. The 10 GB HDD volume can hold that; autoresize is already on.
`db-f1-micro` is 614 MB of RAM and a shared vCPU. The assignment indexes do
not fit beside Postgres and the OS, so probes hit the HDD, and the shared
CPU is saturated while the backfill commits. Assignment will not stay near
the current 0.22 s median during that load.

The tier to use is **`db-custom-1-3840`** (1 dedicated vCPU, 3.75 GB RAM).
`shared_buffers` can be about 1 GB, which holds the sampling indexes, and
the dedicated CPU keeps a range probe on `sample_key` in the milliseconds
while batches commit. `db-g1-small` (1.7 GB, shared CPU) can cache the
indexes when the instance is idle and is still too small while the load is
running. This repo does not change `db_tier`; it stays `db-f1-micro` until
you resize the instance.

Storage: only redistributable JATS is copied. At roughly 60% CC-BY/CC0 and
120 KB average XML, plus a small manifest, the corpus bucket is about
**80–120 GB**. Standard storage in us-east1 is $0.020/GB-month, so about
**$2–4 per month**, plus a few dollars of one-time write operations.
GCP ingress is free. Europe PMC FTP and the AWS Open Data PMC bucket do not
bill us for egress. OpenAlex and Crossref traffic is tens of megabytes.

Time: the Europe PMC path downloads gzip archives (often 30–150 MB) and
parses articles locally, paced at about one archive request per second plus
the metadata calls. A 50k pilot is about **2–4 hours**. One million checkable
articles is about **24–60 hours** of a single 1 vCPU job, spread across
reruns because the task timeout is 24 hours and the checkpoint resumes.
Cloud Run at roughly $0.000024/vCPU-second and $0.0000025/GiB-second is
about **$5–15** for the full job and about **$1** for the pilot. Daily sync
of a few thousand new records is minutes and is lost in that.

Do not point the job at `s3://biorxiv-src-monthly` or
`s3://medrxiv-src-monthly`. Those are requester-pays. A month of MECA is
tens of GB at about $0.09/GB of AWS egress, billed to the AWS account that
signs the request.

## Research site uptime

The public page is `/uptime`. It is unlisted: reachable without sign-in, and
not linked from the menu or the sitemap. JSON is at `/api/uptime`. One round
of checks is:

```bash
python -m publicpapers uptime check
```

Create a Cloud Run job with the same image, service account, environment,
and secrets as `publicpapers-intake`. Copy those values from the intake job
if this machine does not already have them:

```bash
IMAGE="$(gcloud run jobs describe publicpapers-intake --region us-east1 --format='value(spec.template.spec.template.spec.containers[0].image)')"
RUNTIME_SA="$(gcloud run jobs describe publicpapers-intake --region us-east1 --format='value(spec.template.spec.template.spec.serviceAccountName)')"
CONNECTION="$(gcloud sql instances describe publicpapers --format='value(connectionName)')"

gcloud run jobs create publicpapers-uptime \
  --region us-east1 \
  --image "${IMAGE}" \
  --command python \
  --args="-m,publicpapers,uptime,check" \
  --memory 512Mi \
  --task-timeout 900s \
  --service-account "${RUNTIME_SA}" \
  --set-cloudsql-instances "${CONNECTION}" \
  --set-secrets "PUBLICPAPERS_DATABASE_URL=publicpapers-database-url:latest" \
  --set-env-vars "PUBLICPAPERS_DEV_AUTH=0,PUBLICPAPERS_PUBLIC_BASE_URL=https://publicpaper.org,PUBLICPAPERS_STORAGE_BACKEND=gcs,PUBLICPAPERS_GCS_BUCKET=YOUR_PROJECT-publicpapers,PUBLICPAPERS_CONTACT_EMAIL=contact@publicpaper.org"
```

If the job already exists, use `gcloud run jobs update` with the same flags.
Match any extra env vars and secrets that `publicpapers-intake` already has
(`gcloud run jobs describe publicpapers-intake --region us-east1`).

The hourly trigger mirrors `publicpapers-consensus-hourly`: Cloud Scheduler
posts to the Cloud Run Jobs API as the runtime service account.

```bash
gcloud services enable cloudscheduler.googleapis.com

gcloud scheduler jobs create http publicpapers-uptime-hourly \
  --location us-east1 \
  --schedule "0 * * * *" \
  --time-zone "Etc/UTC" \
  --uri "https://us-east1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/YOUR_PROJECT/jobs/publicpapers-uptime:run" \
  --http-method POST \
  --oauth-service-account-email "${RUNTIME_SA}"
```

Grant the scheduler account permission to run the job if the create command
asks for it:

```bash
gcloud run jobs add-iam-policy-binding publicpapers-uptime \
  --region us-east1 \
  --member "serviceAccount:${RUNTIME_SA}" \
  --role roles/run.invoker
```

The page notes that checks run from us-east1, and that `blocked` means the
site refused the automated checker rather than being down.

Visitors can suggest a site from `/uptime`. Suggestions stay pending until a
person reviews them. They are not added to the monitored list automatically.
List pending suggestions with:

```bash
python -m publicpapers uptime suggestions
```

## Operations

```bash
gcloud run jobs execute publicpapers-intake --region us-east1 --wait
gcloud run jobs execute publicpapers-consensus --region us-east1 --wait
gcloud run jobs execute publicpapers-corpus --region us-east1 --wait
gcloud run jobs execute publicpapers-uptime --region us-east1 --wait
gcloud run services logs read publicpapers --region us-east1
```

After a deploy that changes quote, df, or grounding rules, re-check stored
submissions from a one-off container or a local process pointed at the
same database. The web service does not run this pass on startup:

```bash
python -m publicpapers submissions recheck
```

Credit repair, open-question cleanup, and code-unit cleanup also stay off
the web boot path. Run them from a job or a one-off container:

```bash
python -m publicpapers maintenance run
```

The command takes a Postgres advisory lock, walks bounded batches with
statement timeouts, and stores watermarks in `job_watermarks`
(`maint_credits`, `maint_questions`, `maint_code`). The hourly consensus
job already runs this pass, capped at 90 seconds
(`PUBLICPAPERS_MAINTENANCE_BUDGET_SECONDS`). If consensus itself has
already used more than 420 seconds, maintenance is skipped so the 600
second job timeout is not at risk. Each batch commits its watermark, so
the next hourly run resumes. A maintenance error is logged and consensus
still exits with its own status. Leave the consensus job args as
`-m,publicpapers,consensus`. Changing those args or the job timeout is
not required. To run maintenance on its own schedule, create a separate
Cloud Run job with args `-m,publicpapers,maintenance,run`.
Do not add that work back to the web service command.

The same command retires title-less references that have never been
submitted, repairs stored item encoding, and restores automatic voids
that now ground. A second run changes nothing when the stored rows
already match the current rules.

Private logs are rows in `private_logs` and objects under `private-logs/` in
the bucket. There is no public URL for them. The bucket is created with
public access prevention.

## Cost levers

The defaults are a `db-f1-micro` instance, Cloud Run scale-to-zero, and a
512–1024 MiB service. Cloud SQL is the part that bills while idle. Stop or
delete the instance when you are not using the deployment. Snapshots stay in
the bucket until you delete them.
