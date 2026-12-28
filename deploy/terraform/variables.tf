variable "project_id" {
  type        = string
  description = "GCP project that will be billed."
}

variable "region" {
  type        = string
  description = "Region for Cloud Run and Cloud SQL. The live service uses us-east1."
  default     = "us-east1"
}

variable "image" {
  type        = string
  description = "API image, for example REGION-docker.pkg.dev/PROJECT/publicpapers/api:TAG."
}

variable "bucket_name" {
  type        = string
  description = "Globally unique bucket name for snapshots and private logs."
}

variable "corpus_bucket_name" {
  type        = string
  description = "Private bucket for bulk JATS and supplementary manifests. The live project uses publicpapers-517500-corpus."
  default     = "publicpapers-517500-corpus"
}

variable "domain" {
  type        = string
  description = "Public site origin, without a path."
  default     = "https://publicpaper.org"
}

variable "db_tier" {
  type        = string
  description = "Cloud SQL machine tier. db-f1-micro is the small starting size."
  default     = "db-f1-micro"
}

variable "deletion_protection" {
  type        = bool
  description = "Protect the Cloud SQL instance from terraform destroy."
  default     = true
}

variable "github_client_id" {
  type        = string
  description = "GitHub OAuth client id. Stored as publicpapers-github-client-id when set. Callback is DOMAIN/auth/github/callback."
  default     = ""
  sensitive   = true
}

variable "github_client_secret" {
  type        = string
  description = "GitHub OAuth client secret. Stored as publicpapers-github-client-secret when set."
  default     = ""
  sensitive   = true
}

variable "x_client_id" {
  type        = string
  description = "X OAuth 2.0 client id. Stored as publicpapers-x-client-id when set. Callback is DOMAIN/auth/x/callback."
  default     = ""
  sensitive   = true
}

variable "x_client_secret" {
  type        = string
  description = "X OAuth 2.0 client secret. Stored as publicpapers-x-client-secret when set. Both X values are required for X sign-in."
  default     = ""
  sensitive   = true
}
