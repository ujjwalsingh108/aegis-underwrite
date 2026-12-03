# Isolated staging infrastructure

This Terraform root manages a Neon project that is **already dedicated to disposable staging**.
The project is imported so the project-level PITR setting can be managed; Terraform then creates
a `staging` branch, a small read/write compute, a database, an app role, and a private Neon Object
Storage bucket. Never set `neon_project_id` to a production or shared project: this state can
change its PITR retention and `terraform destroy` can delete the imported project.

The Neon provider is pinned to `0.19.0-beta.4`. Terraform 1.10+ is required for ephemeral
variables and import blocks. The API key is marked ephemeral and sensitive; provider-generated role credentials and full
connection URIs are never output. Keep Terraform state in an access-controlled, encrypted backend.
Do not commit `terraform.tfvars`, state files, plans, credentials, or fixture data.

## Set staging-only inputs

Supply values from a secret manager or a protected CI environment. Do not copy production values
or source them implicitly from `.env`. On PowerShell, provision the variables through your
approved secret manager and then run:

```powershell
$env:TF_VAR_neon_api_key = "<staging Neon API key from secret manager>"
$env:TF_VAR_neon_project_id = "<dedicated disposable staging project ID>"
$env:TF_VAR_staging_storage_bucket = "<unique private staging bucket name>"
$env:TF_VAR_pitr_retention_seconds = "604800"
$env:TF_VAR_environment_confirmation = "staging-only"
$env:TF_VAR_staging_project_name = "aegis-underwrite-staging"
$env:TF_VAR_staging_region_id = "<the existing staging project's Neon region>"
```

The project ID, name, and region must all identify the same staging-only project. The project is
imported and managed by Terraform so its project-wide PITR window can be configured; do not import
a production or shared project.

## Plan, review, apply, bootstrap, and migrate

```powershell
terraform -chdir=infra init
terraform -chdir=infra plan -out=staging.tfplan
terraform -chdir=infra show staging.tfplan
terraform -chdir=infra apply staging.tfplan
```

Review the plan for the imported project and every replacement/deletion before applying. Stop if
the plan changes a project name/region unexpectedly, references a production project, exposes a
secret, or proposes unrelated resources.

Neon's API-created roles receive `neon_superuser` membership by default. The bootstrap SQL revokes
that membership and grants only connection, schema usage, and DML on the staging application
database. Run it as the staging project owner using a staging-only administrative connection
retrieved from an approved secret channel:

```powershell
$env:PGPASSWORD = "<staging owner password from secret manager>"
psql "$env:STAGING_ADMIN_DATABASE_URL" -v ON_ERROR_STOP=1 `
  -v db_name="aegis_underwrite_staging" `
  -v app_role="aegis_underwrite_app" `
  -v migration_owner="<staging database owner>" `
  -f infra/bootstrap_least_privilege.sql
```

Run Alembic with a separate, migration-owner staging URL. The application role is deliberately
not the database owner and must not run schema migrations:

```powershell
$env:DATABASE_URL = "<staging migration-owner URL from secret manager>"
python -m alembic upgrade head
python -m alembic current
```

Configure the resulting staging application credentials through the deployment secret manager,
not Terraform outputs or a committed file. `staging_connection_summary` is intentionally
redacted. The staging storage credentials are issued and rotated separately; Terraform does not
export access keys.

## Destroy disposable staging

Confirm the current workspace, state backend, and imported project ID are staging-only before
destroying. The imported project resource is included in destroy:

```powershell
terraform -chdir=infra plan -destroy -out=staging-destroy.tfplan
terraform -chdir=infra show staging-destroy.tfplan
terraform -chdir=infra apply staging-destroy.tfplan
```

The destroy removes the staging project and all resources/data beneath it. Never run this against
a shared environment. The synthetic harness performs this only when
`AEGIS_E2E_DESTROY_STAGING=I_CONFIRM_DISPOSABLE_STAGING` is explicitly set.
