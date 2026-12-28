locals {
  service_name = "publicpapers"
}

resource "google_project_service" "required" {
  for_each = toset([
    "run.googleapis.com",
    "sqladmin.googleapis.com",
    "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com",
    "storage.googleapis.com",
    "iam.googleapis.com",
    "cloudbuild.googleapis.com",
    "sql-component.googleapis.com",
  ])
  service            = each.value
  disable_on_destroy = false
}

resource "google_service_account" "runner" {
  account_id   = "publicpapers-runner"
  display_name = "PublicPapers Cloud Run"
  depends_on   = [google_project_service.required]
}

resource "random_password" "database" {
  length  = 24
  special = false
}

resource "google_sql_database_instance" "postgres" {
  name                = "publicpapers"
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = var.deletion_protection
  depends_on          = [google_project_service.required]

  settings {
    tier              = var.db_tier
    edition           = "ENTERPRISE"
    disk_type         = "PD_HDD"
    disk_size         = 10
    disk_autoresize   = true

    ip_configuration {
      ipv4_enabled = true
    }

    backup_configuration {
      enabled = true
    }
  }
}

resource "google_sql_database" "app" {
  name     = "publicpapers"
  instance = google_sql_database_instance.postgres.name
}

resource "google_sql_user" "app" {
  name     = "publicpapers"
  instance = google_sql_database_instance.postgres.name
  password = random_password.database.result
}

resource "google_storage_bucket" "snapshots" {
  name                        = var.bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  depends_on                  = [google_project_service.required]
}

# Bulk JATS and supplementary manifests. The runner is not granted access
# here; that binding is an operator step in deploy/README.md.
resource "google_storage_bucket" "corpus" {
  name                        = var.corpus_bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  depends_on                  = [google_project_service.required]
}

resource "google_secret_manager_secret" "database_url" {
  secret_id  = "publicpapers-database-url"
  depends_on = [google_project_service.required]
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "database_url" {
  secret = google_secret_manager_secret.database_url.id
  secret_data = format(
    "postgresql+psycopg://publicpapers:%s@/publicpapers?host=/cloudsql/%s",
    random_password.database.result,
    google_sql_database_instance.postgres.connection_name,
  )
}

resource "google_secret_manager_secret" "github_client_id" {
  count      = local.github_oauth_configured ? 1 : 0
  secret_id  = "publicpapers-github-client-id"
  depends_on = [google_project_service.required]
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "github_client_id" {
  count       = local.github_oauth_configured ? 1 : 0
  secret      = google_secret_manager_secret.github_client_id[0].id
  secret_data = var.github_client_id
}

resource "google_secret_manager_secret" "github_client_secret" {
  count      = local.github_oauth_configured ? 1 : 0
  secret_id  = "publicpapers-github-client-secret"
  depends_on = [google_project_service.required]
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "github_client_secret" {
  count       = local.github_oauth_configured ? 1 : 0
  secret      = google_secret_manager_secret.github_client_secret[0].id
  secret_data = var.github_client_secret
}

resource "google_secret_manager_secret_iam_member" "database_url" {
  secret_id = google_secret_manager_secret.database_url.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runner.email}"
}

resource "google_secret_manager_secret_iam_member" "github_client_id" {
  count     = local.github_oauth_configured ? 1 : 0
  secret_id = google_secret_manager_secret.github_client_id[0].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runner.email}"
}

resource "google_secret_manager_secret_iam_member" "github_client_secret" {
  count     = local.github_oauth_configured ? 1 : 0
  secret_id = google_secret_manager_secret.github_client_secret[0].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runner.email}"
}

resource "google_secret_manager_secret" "x_client_id" {
  count      = local.x_oauth_configured ? 1 : 0
  secret_id  = "publicpapers-x-client-id"
  depends_on = [google_project_service.required]
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "x_client_id" {
  count       = local.x_oauth_configured ? 1 : 0
  secret      = google_secret_manager_secret.x_client_id[0].id
  secret_data = var.x_client_id
}

resource "google_secret_manager_secret" "x_client_secret" {
  count      = local.x_oauth_configured ? 1 : 0
  secret_id  = "publicpapers-x-client-secret"
  depends_on = [google_project_service.required]
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "x_client_secret" {
  count       = local.x_oauth_configured ? 1 : 0
  secret      = google_secret_manager_secret.x_client_secret[0].id
  secret_data = var.x_client_secret
}

resource "google_secret_manager_secret_iam_member" "x_client_id" {
  count     = local.x_oauth_configured ? 1 : 0
  secret_id = google_secret_manager_secret.x_client_id[0].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runner.email}"
}

resource "google_secret_manager_secret_iam_member" "x_client_secret" {
  count     = local.x_oauth_configured ? 1 : 0
  secret_id = google_secret_manager_secret.x_client_secret[0].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runner.email}"
}

resource "google_project_iam_member" "cloudsql" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.runner.email}"
}

resource "google_storage_bucket_iam_member" "snapshots" {
  bucket = google_storage_bucket.snapshots.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.runner.email}"
}

locals {
  github_oauth_configured = var.github_client_id != "" && var.github_client_secret != ""
  x_oauth_configured      = var.x_client_id != "" && var.x_client_secret != ""
  run_env = [
    { name = "PUBLICPAPERS_DEV_AUTH", value = "0" },
    { name = "PUBLICPAPERS_PUBLIC_BASE_URL", value = var.domain },
    { name = "PUBLICPAPERS_STORAGE_BACKEND", value = "gcs" },
    { name = "PUBLICPAPERS_GCS_BUCKET", value = google_storage_bucket.snapshots.name },
    { name = "PUBLICPAPERS_CORPUS_BUCKET", value = google_storage_bucket.corpus.name },
    { name = "PUBLICPAPERS_CLEAN_PASS_WEIGHT", value = "3" },
    { name = "PUBLICPAPERS_FLAG_WEIGHT", value = "4" },
    { name = "PUBLICPAPERS_CONTACT_EMAIL", value = "contact@publicpaper.org" },
  ]
}

resource "google_cloud_run_v2_service" "api" {
  name       = local.service_name
  location   = var.region
  ingress    = "INGRESS_TRAFFIC_ALL"
  depends_on = [google_project_service.required]

  template {
    service_account = google_service_account.runner.email
    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }
    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = [google_sql_database_instance.postgres.connection_name]
      }
    }
    containers {
      image = var.image
      ports {
        container_port = 8080
      }
      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
      }
      dynamic "env" {
        for_each = local.run_env
        content {
          name  = env.value.name
          value = env.value.value
        }
      }
      env {
        name = "PUBLICPAPERS_DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.database_url.secret_id
            version = "latest"
          }
        }
      }
      dynamic "env" {
        for_each = local.github_oauth_configured ? [1] : []
        content {
          name = "PUBLICPAPERS_GITHUB_CLIENT_ID"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.github_client_id[0].secret_id
              version = "latest"
            }
          }
        }
      }
      dynamic "env" {
        for_each = local.github_oauth_configured ? [1] : []
        content {
          name = "PUBLICPAPERS_GITHUB_CLIENT_SECRET"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.github_client_secret[0].secret_id
              version = "latest"
            }
          }
        }
      }
      dynamic "env" {
        for_each = local.x_oauth_configured ? [1] : []
        content {
          name = "PUBLICPAPERS_X_CLIENT_ID"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.x_client_id[0].secret_id
              version = "latest"
            }
          }
        }
      }
      dynamic "env" {
        for_each = local.x_oauth_configured ? [1] : []
        content {
          name = "PUBLICPAPERS_X_CLIENT_SECRET"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.x_client_secret[0].secret_id
              version = "latest"
            }
          }
        }
      }
      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }
      startup_probe {
        http_get {
          path = "/health"
        }
      }
    }
  }
}

resource "google_cloud_run_v2_service_iam_member" "public" {
  name     = google_cloud_run_v2_service.api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

resource "google_cloud_run_v2_job" "intake" {
  name       = "publicpapers-intake"
  location   = var.region
  depends_on = [google_project_service.required]

  template {
    template {
      service_account = google_service_account.runner.email
      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.postgres.connection_name]
        }
      }
      containers {
        image   = var.image
        command = ["python", "-m", "publicpapers"]
        args    = ["intake", "--limit", "20"]
        dynamic "env" {
          for_each = local.run_env
          content {
            name  = env.value.name
            value = env.value.value
          }
        }
        env {
          name = "PUBLICPAPERS_DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.database_url.secret_id
              version = "latest"
            }
          }
        }
        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }
    }
  }
}

resource "google_cloud_run_v2_job" "corpus" {
  name       = "publicpapers-corpus"
  location   = var.region
  depends_on = [google_project_service.required]

  template {
    template {
      timeout         = "86400s"
      max_retries     = 1
      service_account = google_service_account.runner.email
      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.postgres.connection_name]
        }
      }
      containers {
        image   = var.image
        command = ["python"]
        args    = ["-m", "publicpapers", "corpus", "sync"]
        resources {
          limits = {
            cpu    = "1"
            memory = "2Gi"
          }
        }
        dynamic "env" {
          for_each = local.run_env
          content {
            name  = env.value.name
            value = env.value.value
          }
        }
        env {
          name = "PUBLICPAPERS_DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.database_url.secret_id
              version = "latest"
            }
          }
        }
        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }
    }
  }
}

resource "google_cloud_run_v2_job" "consensus" {
  name       = "publicpapers-consensus"
  location   = var.region
  depends_on = [google_project_service.required]

  template {
    template {
      service_account = google_service_account.runner.email
      volumes {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.postgres.connection_name]
        }
      }
      containers {
        image   = var.image
        command = ["python", "-m", "publicpapers"]
        args    = ["consensus"]
        dynamic "env" {
          for_each = local.run_env
          content {
            name  = env.value.name
            value = env.value.value
          }
        }
        env {
          name = "PUBLICPAPERS_DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.database_url.secret_id
              version = "latest"
            }
          }
        }
        volume_mounts {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }
    }
  }
}
