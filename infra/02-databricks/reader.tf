# --- Read-only identity for Claude (MCP), STEG6-PLAN.md section 4 -------------
#
# The minimum of step 4's dbx_analysts role that works without the account console: one workspace-level
# service principal that can read gold and nothing else. It's granted directly, not through a group, because
# workspace-local groups can't be used in Unity Catalog grants (README, Kjente begrensninger).
#
# The OAuth secret is NOT created here. databricks_service_principal_secret would put it in Terraform state,
# and CI can read state. It's generated once outside Terraform and kept in mcp/.env (gitignored).

resource "databricks_service_principal" "mcp_reader" {
  display_name          = "sp-mcp-reader"
  databricks_sql_access = true  # needed for the SQL warehouse and Genie
  workspace_access      = false # no notebooks, no workspace UI
  allow_cluster_create  = false
}

locals {
  # Nothing on bronze, silver or audit. No BROWSE: it doesn't need to know other schemas exist.
  # Schema level, so the grant survives dbt's create or replace of every gold table.
  reader_grants = {
    catalog = { catalog = databricks_catalog.this.name, privileges = ["USE_CATALOG"] }
    gold    = { schema = databricks_schema.medallion["gold"].id, privileges = ["USE_SCHEMA", "SELECT"] }
  }
}

resource "databricks_grant" "mcp_reader" {
  for_each = local.reader_grants

  catalog = try(each.value.catalog, null)
  schema  = try(each.value.schema, null)

  principal  = databricks_service_principal.mcp_reader.application_id
  privileges = each.value.privileges
}

# Authoritative for the warehouse ACL: anything not listed here (apart from the owner and the inherited
# admins group) is removed on apply. Before this step the ACL was only the owner and admins.
resource "databricks_permissions" "warehouse" {
  sql_endpoint_id = databricks_sql_endpoint.this.id

  access_control {
    service_principal_name = databricks_service_principal.mcp_reader.application_id
    permission_level       = "CAN_USE" # run queries. Not CAN_MANAGE: can't resize, stop or reconfigure it
  }
}
