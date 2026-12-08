# --- AI/BI dashboard on gold, STEG6-PLAN.md sections 2-3 ----------------------
#
# The layout lives in dashboards/regnskap.lvdash.json. To change it: edit the dashboard in the UI, export it
# (⋮ → Export), overwrite the JSON, open a PR. Terraform sees the change through the file's hash.
#
# The datasets use unqualified table names. dataset_catalog/dataset_schema point them at this environment's
# gold schema, so the same JSON works for another catalog.

# Not /Shared: the built-in group `users` has CAN_MANAGE on everything in /Shared, and every identity is in
# `users`, sp-mcp-reader included. mcp/check_reader.py proved the reader could edit the Genie space there.
# A top-level folder inherits only `admins`. Access is then granted per object, explicitly.
resource "databricks_directory" "regnskap" {
  path = "/Regnskap" # written without /Workspace, the way Databricks stores it
}

resource "databricks_dashboard" "regnskap" {
  display_name    = "Regnskap – oversikt"
  file_path       = "${path.module}/../../dashboards/regnskap.lvdash.json"
  warehouse_id    = databricks_sql_endpoint.this.id
  parent_path     = databricks_directory.regnskap.path
  dataset_catalog = databricks_catalog.this.name
  dataset_schema  = databricks_schema.medallion["gold"].name

  # Viewers query with their own Unity Catalog permissions. With embedded credentials, everyone who can open
  # the dashboard would see what the publisher (the owner of every table) can see.
  embed_credentials = false
}
