variable "neon_api_key" {
  description = "Neon personal API key supplied through a secret manager or TF_VAR environment."
  type        = string
  sensitive   = true
  ephemeral   = true
}

variable "neon_project_id" {
  description = "ID of a dedicated, disposable staging-only Neon project to import/manage."
  type        = string
}

variable "staging_storage_bucket" {
  description = "Private Neon Object Storage bucket name dedicated to staging."
  type        = string
  sensitive   = true
}

variable "pitr_retention_seconds" {
  description = "Project PITR retention window in seconds for the staging-only Neon project."
  type        = number
  default     = 604800

  validation {
    condition     = var.pitr_retention_seconds >= 3600 && var.pitr_retention_seconds <= 604800
    error_message = "PITR retention must be between 3600 seconds and 604800 seconds."
  }
}

variable "staging_project_name" {
  description = "Name of the dedicated project being imported; it must already identify staging."
  type        = string
  default     = "aegis-underwrite-staging"
}

variable "staging_region_id" {
  description = "Neon region of the existing staging-only project; must match its current region."
  type        = string
  default     = "aws-us-east-2"
}

variable "staging_database_name" {
  description = "Database created on the isolated staging branch."
  type        = string
  default     = "aegis_underwrite_staging"
}

variable "staging_app_role" {
  description = "Non-human application role, restricted after provisioning with bootstrap_least_privilege.sql."
  type        = string
  default     = "aegis_underwrite_app"
}

variable "environment_confirmation" {
  description = "Explicit guard: set to staging-only before planning or applying."
  type        = string
  sensitive   = true

  validation {
    condition     = var.environment_confirmation == "staging-only"
    error_message = "This configuration is only for a dedicated staging project."
  }
}
