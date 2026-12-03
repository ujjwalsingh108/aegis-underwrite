terraform {
  required_version = ">= 1.10.0"

  required_providers {
    neon = {
      source  = "neondatabase/neon"
      version = "0.19.0-beta.4"
    }
  }
}

provider "neon" {
  api_key = var.neon_api_key
}

import {
  to = neon_project.staging
  id = var.neon_project_id
}

resource "neon_project" "staging" {
  name                      = var.staging_project_name
  region_id                 = var.staging_region_id
  history_retention_seconds = var.pitr_retention_seconds
}

resource "neon_branch" "staging" {
  project_id = neon_project.staging.id
  parent_id  = neon_project.staging.branch.id
  name       = "staging"
}

resource "neon_endpoint" "staging" {
  project_id               = neon_project.staging.id
  branch_id                = neon_branch.staging.id
  autoscaling_limit_min_cu = 0.25
  autoscaling_limit_max_cu = 1
}

resource "neon_role" "application" {
  project_id = neon_project.staging.id
  branch_id  = neon_branch.staging.id
  name       = var.staging_app_role

  depends_on = [neon_endpoint.staging]
}

resource "neon_database" "application" {
  project_id = neon_project.staging.id
  branch_id  = neon_branch.staging.id
  name       = var.staging_database_name
  owner_name = neon_project.staging.database_user

  depends_on = [neon_endpoint.staging]
}

resource "neon_bucket" "staging" {
  project_id = neon_project.staging.id
  branch_id  = neon_branch.staging.id
  name       = var.staging_storage_bucket
}
