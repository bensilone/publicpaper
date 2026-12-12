output "service_url" {
  value       = google_cloud_run_v2_service.api.uri
  description = "Cloud Run URL before publicpapers.io is mapped."
}

output "sql_connection" {
  value = google_sql_database_instance.postgres.connection_name
}

output "bucket" {
  value = google_storage_bucket.snapshots.name
}

output "intake_job" {
  value = google_cloud_run_v2_job.intake.name
}

output "consensus_job" {
  value = google_cloud_run_v2_job.consensus.name
}
