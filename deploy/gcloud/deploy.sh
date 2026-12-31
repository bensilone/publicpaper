#!/usr/bin/env bash
# Build and deploy Public Paper with gcloud. This spends GCP credit.
# It does not enable dev auth. Review deploy/README.md before running.
set -euo pipefail

: "${GCP_PROJECT:?Set GCP_PROJECT}"
: "${GCP_REGION:=us-east1}"
: "${GCP_BUCKET:?Set GCP_BUCKET to a globally unique bucket name}"
: "${GCP_CORPUS_BUCKET:=publicpapers-517500-corpus}"
: "${GITHUB_CLIENT_ID:=}"
: "${GITHUB_CLIENT_SECRET:=}"
: "${X_CLIENT_ID:=}"
: "${X_CLIENT_SECRET:=}"
: "${PUBLIC_BASE_URL:=https://publicpaper.org}"

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
REPO="${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT}/publicpapers"
IMAGE="${REPO}/api:$(date +%Y%m%d%H%M%S)"
SQL_INSTANCE="publicpapers"
DB_PASSWORD="$(openssl rand -hex 16)"
RUNTIME_SA="publicpapers-runner@${GCP_PROJECT}.iam.gserviceaccount.com"

gcloud config set project "${GCP_PROJECT}"
gcloud services enable \
  run.googleapis.com \
  sqladmin.googleapis.com \
  secretmanager.googleapis.com \
  artifactregistry.googleapis.com \
  storage.googleapis.com \
  iam.googleapis.com \
  cloudbuild.googleapis.com \
  sql-component.googleapis.com

gcloud artifacts repositories describe publicpapers --location="${GCP_REGION}" \
  >/dev/null 2>&1 || \
  gcloud artifacts repositories create publicpapers \
    --repository-format=docker \
    --location="${GCP_REGION}"

if ! gcloud iam service-accounts describe "${RUNTIME_SA}" >/dev/null 2>&1; then
  gcloud iam service-accounts create publicpapers-runner --display-name="PublicPapers Cloud Run"
fi

gcloud projects add-iam-policy-binding "${GCP_PROJECT}" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/cloudsql.client" \
  --quiet >/dev/null

if ! gcloud sql instances describe "${SQL_INSTANCE}" >/dev/null 2>&1; then
  gcloud sql instances create "${SQL_INSTANCE}" \
    --database-version=POSTGRES_16 \
    --tier=db-f1-micro \
    --edition=ENTERPRISE \
    --storage-type=HDD \
    --storage-size=10 \
    --region="${GCP_REGION}" \
    --storage-auto-increase
fi

gcloud sql databases describe publicpapers --instance="${SQL_INSTANCE}" >/dev/null 2>&1 || \
  gcloud sql databases create publicpapers --instance="${SQL_INSTANCE}"

gcloud sql users create publicpapers \
  --instance="${SQL_INSTANCE}" \
  --password="${DB_PASSWORD}" \
  >/dev/null 2>&1 || \
  gcloud sql users set-password publicpapers \
    --instance="${SQL_INSTANCE}" \
    --password="${DB_PASSWORD}"

CONNECTION="$(gcloud sql instances describe "${SQL_INSTANCE}" --format='value(connectionName)')"
DATABASE_URL="postgresql+psycopg://publicpapers:${DB_PASSWORD}@/publicpapers?host=/cloudsql/${CONNECTION}"

if ! gcloud storage buckets describe "gs://${GCP_BUCKET}" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://${GCP_BUCKET}" \
    --location="${GCP_REGION}" \
    --uniform-bucket-level-access \
    --public-access-prevention
fi
gcloud storage buckets add-iam-policy-binding "gs://${GCP_BUCKET}" \
  --member="serviceAccount:${RUNTIME_SA}" \
  --role="roles/storage.objectAdmin" >/dev/null

# Corpus bucket is private and uniform. IAM for the runner is not applied here.
if ! gcloud storage buckets describe "gs://${GCP_CORPUS_BUCKET}" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://${GCP_CORPUS_BUCKET}" \
    --location="${GCP_REGION}" \
    --uniform-bucket-level-access \
    --public-access-prevention
fi

create_secret() {
  local name="$1"
  local value="$2"
  if ! gcloud secrets describe "${name}" >/dev/null 2>&1; then
    gcloud secrets create "${name}" --replication-policy=automatic
  fi
  printf '%s' "${value}" | gcloud secrets versions add "${name}" --data-file=- >/dev/null
  gcloud secrets add-iam-policy-binding "${name}" \
    --member="serviceAccount:${RUNTIME_SA}" \
    --role="roles/secretmanager.secretAccessor" >/dev/null
}

create_secret publicpapers-database-url "${DATABASE_URL}"
SECRETS="PUBLICPAPERS_DATABASE_URL=publicpapers-database-url:latest"
if [ -n "${GITHUB_CLIENT_ID}" ] && [ -n "${GITHUB_CLIENT_SECRET}" ]; then
  create_secret publicpapers-github-client-id "${GITHUB_CLIENT_ID}"
  create_secret publicpapers-github-client-secret "${GITHUB_CLIENT_SECRET}"
  SECRETS="${SECRETS},PUBLICPAPERS_GITHUB_CLIENT_ID=publicpapers-github-client-id:latest,PUBLICPAPERS_GITHUB_CLIENT_SECRET=publicpapers-github-client-secret:latest"
else
  echo "GitHub OAuth not configured: deploying without GitHub secrets."
fi
if [ -n "${X_CLIENT_ID}" ] && [ -n "${X_CLIENT_SECRET}" ]; then
  create_secret publicpapers-x-client-id "${X_CLIENT_ID}"
  create_secret publicpapers-x-client-secret "${X_CLIENT_SECRET}"
  SECRETS="${SECRETS},PUBLICPAPERS_X_CLIENT_ID=publicpapers-x-client-id:latest,PUBLICPAPERS_X_CLIENT_SECRET=publicpapers-x-client-secret:latest"
else
  echo "X OAuth not configured: deploying without X secrets."
fi

gcloud builds submit "${ROOT}" --config "${ROOT}/deploy/gcloud/cloudbuild.yaml" --substitutions "_IMAGE=${IMAGE}"

ENV_VARS="PUBLICPAPERS_DEV_AUTH=0,PUBLICPAPERS_PUBLIC_BASE_URL=${PUBLIC_BASE_URL},PUBLICPAPERS_STORAGE_BACKEND=gcs,PUBLICPAPERS_GCS_BUCKET=${GCP_BUCKET},PUBLICPAPERS_CORPUS_BUCKET=${GCP_CORPUS_BUCKET},PUBLICPAPERS_CLEAN_PASS_WEIGHT=3,PUBLICPAPERS_FLAG_WEIGHT=4,PUBLICPAPERS_CONTACT_EMAIL=contact@publicpaper.org"
ENV_FLAGS=(
  --set-env-vars "${ENV_VARS}"
  --set-secrets "${SECRETS}"
  --service-account "${RUNTIME_SA}"
  --add-cloudsql-instances "${CONNECTION}"
)

gcloud run deploy publicpapers \
  --image "${IMAGE}" \
  --region "${GCP_REGION}" \
  --port 8080 \
  --memory 1Gi \
  --cpu 1 \
  --min-instances 0 \
  --max-instances 2 \
  --allow-unauthenticated \
  "${ENV_FLAGS[@]}"

JOB_FLAGS=(
  --set-env-vars "${ENV_VARS}"
  --set-secrets "${SECRETS}"
  --service-account "${RUNTIME_SA}"
  --set-cloudsql-instances "${CONNECTION}"
)

deploy_job() {
  local name="$1"
  local args="$2"
  shift 2
  if gcloud run jobs describe "${name}" --region "${GCP_REGION}" >/dev/null 2>&1; then
    gcloud run jobs update "${name}" \
      --region "${GCP_REGION}" \
      --image "${IMAGE}" \
      "${JOB_FLAGS[@]}" \
      --command python \
      --args="${args}" \
      "$@"
  else
    gcloud run jobs create "${name}" \
      --region "${GCP_REGION}" \
      --image "${IMAGE}" \
      "${JOB_FLAGS[@]}" \
      --command python \
      --args="${args}" \
      "$@"
  fi
}

deploy_job publicpapers-intake "-m,publicpapers,intake,--limit,20"
deploy_job publicpapers-consensus "-m,publicpapers,consensus"
deploy_job publicpapers-corpus "-m,publicpapers,corpus,sync" \
  --task-timeout=86400 \
  --memory=2Gi \
  --cpu=1

echo
echo "Service:"
gcloud run services describe publicpapers --region "${GCP_REGION}" --format='value(status.url)'
PUBLIC_HOST="${PUBLIC_BASE_URL#https://}"
PUBLIC_HOST="${PUBLIC_HOST#http://}"
PUBLIC_HOST="${PUBLIC_HOST%%/*}"
echo "Map ${PUBLIC_BASE_URL} after verifying the domain:"
echo "  gcloud beta run domain-mappings create --service publicpapers --domain ${PUBLIC_HOST} --region ${GCP_REGION}"
echo "  gcloud beta run domain-mappings create --service publicpapers --domain www.publicpaper.org --region ${GCP_REGION}"
echo "Then run the intake job:"
echo "  gcloud run jobs execute publicpapers-intake --region ${GCP_REGION}"
echo "Grant the runner access to the corpus bucket before the corpus job (this script does not):"
echo "  gcloud storage buckets add-iam-policy-binding gs://${GCP_CORPUS_BUCKET} \\"
echo "    --member=serviceAccount:${RUNTIME_SA} \\"
echo "    --role=roles/storage.objectAdmin"
