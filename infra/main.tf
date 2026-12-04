# Stretch goal for Saturday: the same Azure setup as code.
# Not yet run against Azure. Expect to fix a detail or two on first `terraform plan`.
#
# What it creates: resource group, Log Analytics + App Insights, container registry,
# a user-assigned managed identity, Key Vault (RBAC), Postgres Flexible Server,
# Container Apps environment, the API app, and a scheduled sync job.

terraform {
  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = "~> 4.0" }
    random  = { source = "hashicorp/random", version = "~> 3.6" }
  }
}

provider "azurerm" {
  features {}
  subscription_id = var.subscription_id
}

data "azurerm_client_config" "current" {}

locals {
  name = var.prefix
  tags = { app = "pipeline-assistant", owner = var.owner }
}

resource "azurerm_resource_group" "rg" {
  name     = "rg-${local.name}"
  location = var.location
  tags     = local.tags
}

# --- observability ----------------------------------------------------------

resource "azurerm_log_analytics_workspace" "logs" {
  name                = "log-${local.name}"
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
  sku                 = "PerGB2018"
  retention_in_days   = 30
}

resource "azurerm_application_insights" "ai" {
  name                = "appi-${local.name}"
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
  workspace_id        = azurerm_log_analytics_workspace.logs.id
  application_type    = "web"
}

# --- identity: the app's own identity, no passwords -------------------------

resource "azurerm_user_assigned_identity" "app" {
  name                = "id-${local.name}"
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
}

# --- registry ---------------------------------------------------------------

resource "azurerm_container_registry" "acr" {
  name                = replace("acr${local.name}", "-", "")
  location            = azurerm_resource_group.rg.location
  resource_group_name = azurerm_resource_group.rg.name
  sku                 = "Basic"
  admin_enabled       = false # pull with managed identity instead
}

resource "azurerm_role_assignment" "acr_pull" {
  scope                = azurerm_container_registry.acr.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

# --- secrets ----------------------------------------------------------------

resource "azurerm_key_vault" "kv" {
  name                      = "kv-${local.name}"
  location                  = azurerm_resource_group.rg.location
  resource_group_name       = azurerm_resource_group.rg.name
  tenant_id                 = data.azurerm_client_config.current.tenant_id
  sku_name                  = "standard"
  enable_rbac_authorization = true
  purge_protection_enabled  = false
}

# You (the deployer) can write secrets; the app can only read them.
resource "azurerm_role_assignment" "kv_deployer" {
  scope                = azurerm_key_vault.kv.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_client_config.current.object_id
}

resource "azurerm_role_assignment" "kv_app_read" {
  scope                = azurerm_key_vault.kv.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

# --- database ---------------------------------------------------------------

resource "random_password" "pg" {
  length  = 32
  special = false
}

resource "azurerm_postgresql_flexible_server" "pg" {
  name                          = "pg-${local.name}"
  location                      = azurerm_resource_group.rg.location
  resource_group_name           = azurerm_resource_group.rg.name
  version                       = "16"
  sku_name                      = "B_Standard_B1ms" # smallest, cheapest
  storage_mb                    = 32768
  backup_retention_days         = 7 # automatic daily backups
  administrator_login           = "pgadmin"
  administrator_password        = random_password.pg.result
  public_network_access_enabled = true # demo only; a real build uses a private endpoint
  lifecycle {
    ignore_changes = [zone]
  }
}

resource "azurerm_postgresql_flexible_server_firewall_rule" "azure" {
  name             = "allow-azure-services"
  server_id        = azurerm_postgresql_flexible_server.pg.id
  start_ip_address = "0.0.0.0"
  end_ip_address   = "0.0.0.0"
}

resource "azurerm_postgresql_flexible_server_database" "db" {
  name      = "pipeline"
  server_id = azurerm_postgresql_flexible_server.pg.id
}

resource "azurerm_key_vault_secret" "database_url" {
  name         = "database-url"
  key_vault_id = azurerm_key_vault.kv.id
  value        = "postgresql+psycopg://pgadmin:${random_password.pg.result}@${azurerm_postgresql_flexible_server.pg.fqdn}:5432/pipeline?sslmode=require"
  depends_on   = [azurerm_role_assignment.kv_deployer]
}

# API keys: set these yourself so they never sit in Terraform state:
#   az keyvault secret set --vault-name kv-<prefix> --name anthropic-api-key --value <key>
#   az keyvault secret set --vault-name kv-<prefix> --name hubspot-token --value <token>
#   az keyvault secret set --vault-name kv-<prefix> --name admin-key --value <random>

locals {
  kv_uri = azurerm_key_vault.kv.vault_uri
  secrets = {
    "database-url"      = "${local.kv_uri}secrets/database-url"
    "anthropic-api-key" = "${local.kv_uri}secrets/anthropic-api-key"
    "hubspot-token"     = "${local.kv_uri}secrets/hubspot-token"
    "admin-key"         = "${local.kv_uri}secrets/admin-key"
  }
  env_from_secrets = {
    DATABASE_URL      = "database-url"
    ANTHROPIC_API_KEY = "anthropic-api-key"
    HUBSPOT_TOKEN     = "hubspot-token"
    ADMIN_KEY         = "admin-key"
  }
  image = "${azurerm_container_registry.acr.login_server}/pipeline-assistant:${var.image_tag}"
}

# --- compute ----------------------------------------------------------------

resource "azurerm_container_app_environment" "env" {
  name                       = "cae-${local.name}"
  location                   = azurerm_resource_group.rg.location
  resource_group_name        = azurerm_resource_group.rg.name
  log_analytics_workspace_id = azurerm_log_analytics_workspace.logs.id
}

resource "azurerm_container_app" "api" {
  name                         = "ca-${local.name}"
  container_app_environment_id = azurerm_container_app_environment.env.id
  resource_group_name          = azurerm_resource_group.rg.name
  revision_mode                = "Single"

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }

  registry {
    server   = azurerm_container_registry.acr.login_server
    identity = azurerm_user_assigned_identity.app.id
  }

  dynamic "secret" {
    for_each = local.secrets
    content {
      name                = secret.key
      key_vault_secret_id = secret.value
      identity            = azurerm_user_assigned_identity.app.id
    }
  }

  ingress {
    external_enabled = true
    target_port      = 8000
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = 0 # scale to zero when idle
    max_replicas = 2

    container {
      name   = "api"
      image  = local.image
      cpu    = 0.25
      memory = "0.5Gi"

      dynamic "env" {
        for_each = local.env_from_secrets
        content {
          name        = env.key
          secret_name = env.value
        }
      }
      env {
        name  = "APPLICATIONINSIGHTS_CONNECTION_STRING"
        value = azurerm_application_insights.ai.connection_string
      }

      liveness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/health"
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image] # CI/CD owns the image tag
  }

  depends_on = [azurerm_role_assignment.acr_pull, azurerm_role_assignment.kv_app_read]
}

# Scheduled sync: every 15 minutes. Fails loudly (non-zero exit) so alerts can fire.
resource "azurerm_container_app_job" "sync" {
  name                         = "job-${local.name}-sync"
  location                     = azurerm_resource_group.rg.location
  resource_group_name          = azurerm_resource_group.rg.name
  container_app_environment_id = azurerm_container_app_environment.env.id
  replica_timeout_in_seconds   = 600
  replica_retry_limit          = 1

  schedule_trigger_config {
    cron_expression = "*/15 * * * *"
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }

  registry {
    server   = azurerm_container_registry.acr.login_server
    identity = azurerm_user_assigned_identity.app.id
  }

  dynamic "secret" {
    for_each = local.secrets
    content {
      name                = secret.key
      key_vault_secret_id = secret.value
      identity            = azurerm_user_assigned_identity.app.id
    }
  }

  template {
    container {
      name    = "sync"
      image   = local.image
      cpu     = 0.25
      memory  = "0.5Gi"
      command = ["python", "-m", "app.sync_job"]

      dynamic "env" {
        for_each = local.env_from_secrets
        content {
          name        = env.key
          secret_name = env.value
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }

  depends_on = [azurerm_role_assignment.acr_pull, azurerm_role_assignment.kv_app_read]
}
