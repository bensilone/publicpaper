# Deploy PublicPapers

Nothing in this repository deploys itself. Both paths below create billable
Google Cloud resources in a project you choose. Use one path. Do not apply
Terraform and the shell script to the same project unless you intend them to
manage the same Cloud SQL instance and bucket names.

The running service is one Cloud Run service (`publicpapers`) plus two Cloud
Run jobs (`publicpapers-intake`, `publicpapers-consensus`). Postgres is Cloud
SQL. Snapshots and private logs are objects in one private Cloud Storage
bucket. Dev auth is set to off. The public origin is `https://publicpapers.io`.

## Existing databases

Booting this revision runs an idempotent upgrade. Take a database backup
before the first boot of a revision that adds columns or indexes. No manual
SQL is required when the new Cloud Run revision starts. The upgrade
rewrites Postgres `json` columns to `jsonb`, and adds any of these columns
that are missing: `leases.released_at`, `leases.release_reason`,
`contributors.kinds` (jsonb, default `[]`, meaning every item kind), and
`items.retired_at`, and `submissions.voided_at`. It also runs
`CREATE INDEX IF NOT EXISTS` for `ix_items_kind_paper`,
`ix_items_retired_kind`, `ix_items_confirmed_at`,
`ix_submissions_item_id_touch`, `ix_leases_item_open`, and
`ix_submissions_voided`. The same boot retires reference items that have
no title and no submission, and marks void any stored submission that
fails the current df, n, and quote rules. Voided rows are kept and no
longer count toward consensus. There is no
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
   `https://publicpapers.io/auth/github/callback`. The app needs no
   repository permissions. Sign-in asks only for `read:user`, which includes
   the account creation date used for weight. Tick Enable Device Flow so
   terminal agents can use `POST /api/auth/device`. When you deploy with those
   credentials, the script stores them as Secret Manager secrets
   `publicpapers-github-client-id` and `publicpapers-github-client-secret`.
   Leaving `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` unset deploys the
   service without GitHub sign-in.
4. Decide a globally unique bucket name, for example
   `YOUR_PROJECT-publicpapers`.

Consensus thresholds are environment variables on the service and the jobs:

| Variable | Default | Meaning |
| --- | --- | --- |
| `PUBLICPAPERS_CLEAN_PASS_WEIGHT` | `5` | Weight sum for a consistent result |
| `PUBLICPAPERS_FLAG_WEIGHT` | `8` | Weight sum for a flagged result (use 7–10) |
| `PUBLICPAPERS_CLUSTER_MIN_ACCOUNTS` | `4` | Young accounts on one paper before their weight becomes 0 |
| `PUBLICPAPERS_NEW_ACCOUNT_DAYS` | `30` | GitHub age treated as new |
| `PUBLICPAPERS_LEASE_MINUTES` | `30` | Assignment lease |

A full-weight touch is an established GitHub account with a strong record on
hidden calibration items. See the root README.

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
  -var github_client_secret=YOUR_SECRET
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

Cloud Run first serves a `run.app` URL. After you verify `publicpapers.io` in
Search Console / Cloud Domains:

```bash
gcloud beta run domain-mappings create \
  --service publicpapers \
  --domain publicpapers.io \
  --region us-east1
```

Set the DNS records that command prints. The GitHub callback must use the
same origin as `PUBLICPAPERS_PUBLIC_BASE_URL`.

Until the domain answers, you can set `PUBLICPAPERS_PUBLIC_BASE_URL` to the
`run.app` URL and register that callback with GitHub instead.

## Optional retraction list

Crossref retraction links are checked on every reference submission. To also
consult a Retraction Watch export, put the CSV in the bucket or on the
instance and set `PUBLICPAPERS_RETRACTION_WATCH_CSV` to that file. The loader
reads an `OriginalPaperDOI` column. The file is not fetched by this repo.

## Operations

```bash
gcloud run jobs execute publicpapers-intake --region us-east1 --wait
gcloud run jobs execute publicpapers-consensus --region us-east1 --wait
gcloud run services logs read publicpapers --region us-east1
```

Private logs are rows in `private_logs` and objects under `private-logs/` in
the bucket. There is no public URL for them. The bucket is created with
public access prevention.

## Cost levers

The defaults are a `db-f1-micro` instance, Cloud Run scale-to-zero, and a
512–1024 MiB service. Cloud SQL is the part that bills while idle. Stop or
delete the instance when you are not using the deployment. Snapshots stay in
the bucket until you delete them.
