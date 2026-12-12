# Deploy PublicPapers

Nothing in this repository deploys itself. Both paths below create billable
Google Cloud resources in a project you choose. Use one path. Do not apply
Terraform and the shell script to the same project unless you intend them to
manage the same Cloud SQL instance and bucket names.

The running service is one Cloud Run service (`publicpapers`) plus two Cloud
Run jobs (`publicpapers-intake`, `publicpapers-consensus`). Postgres is Cloud
SQL. Snapshots and private logs are objects in one private Cloud Storage
bucket. Dev auth is set to off. The public origin is `https://publicpapers.io`.

## Before either path

1. Create a GCP project and a billing account. Note the project id.
2. Install the [Google Cloud SDK](https://cloud.google.com/sdk) and run
   `gcloud auth login` and `gcloud auth application-default login`.
3. Create a GitHub OAuth app at GitHub → Settings → Developer settings →
   OAuth Apps. The authorization callback URL is:

   `https://publicpapers.io/auth/github/callback`

   The app needs no repository permissions. The sign-in request asks only
   for `read:user`, which includes the account creation date used for weight.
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
  -var region=us-central1 \
  -var bucket_name=YOUR_PROJECT-publicpapers \
  -var image=us-central1-docker.pkg.dev/YOUR_PROJECT/publicpapers/api:TAG \
  -var github_client_id=YOUR_ID \
  -var github_client_secret=YOUR_SECRET
```

Build the image first, because Terraform only deploys an image that already
exists:

```bash
gcloud services enable artifactregistry.googleapis.com cloudbuild.googleapis.com
gcloud artifacts repositories create publicpapers \
  --repository-format=docker --location=us-central1
gcloud builds submit . \
  --tag us-central1-docker.pkg.dev/YOUR_PROJECT/publicpapers/api:TAG
```

Run the first intake after apply:

```bash
gcloud run jobs execute publicpapers-intake --region us-central1 --wait
```

Terraform stores the database password in Secret Manager and in the Terraform
state. Keep the state private. `deletion_protection` defaults to true.

## Path B: gcloud script

From the repository root, with the SDK logged in:

```bash
export GCP_PROJECT=YOUR_PROJECT
export GCP_REGION=us-central1
export GCP_BUCKET=YOUR_PROJECT-publicpapers
export GITHUB_CLIENT_ID=...
export GITHUB_CLIENT_SECRET=...
bash deploy/gcloud/deploy.sh
gcloud run jobs execute publicpapers-intake --region "$GCP_REGION" --wait
```

The script creates Cloud SQL, the bucket, the service account, secrets, the
image, the Cloud Run service, and both jobs. Re-running it adds new secret
versions and updates the service. It does not delete data.

## Domain

Cloud Run first serves a `run.app` URL. After you verify `publicpapers.io` in
Search Console / Cloud Domains:

```bash
gcloud beta run domain-mappings create \
  --service publicpapers \
  --domain publicpapers.io \
  --region us-central1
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
gcloud run jobs execute publicpapers-intake --region us-central1 --wait
gcloud run jobs execute publicpapers-consensus --region us-central1 --wait
gcloud run services logs read publicpapers --region us-central1
```

Private logs are rows in `private_logs` and objects under `private-logs/` in
the bucket. There is no public URL for them. The bucket is created with
public access prevention.

## Cost levers

The defaults are a `db-f1-micro` instance, Cloud Run scale-to-zero, and a
512–1024 MiB service. Cloud SQL is the part that bills while idle. Stop or
delete the instance when you are not using the deployment. Snapshots stay in
the bucket until you delete them.
