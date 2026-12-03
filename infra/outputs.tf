output "staging_connection_summary" {
  description = "Safe connection metadata. Passwords and connection URIs are intentionally omitted."
  value = {
    environment     = "staging"
    project_id      = "[redacted]"
    branch_id       = neon_branch.staging.id
    endpoint_host   = neon_endpoint.staging.host
    database        = neon_database.application.name
    application_role = neon_role.application.name
    storage_bucket  = "[redacted]"
    connection_uri  = "[redacted; inject through an approved secret channel]"
  }
}

output "staging_pitr_retention_seconds" {
  description = "Configured PITR history retention for the staging-only project."
  value       = neon_project.staging.history_retention_seconds
}
