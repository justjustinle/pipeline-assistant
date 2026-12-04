output "app_url" {
  value = "https://${azurerm_container_app.api.ingress[0].fqdn}"
}

output "acr_name" {
  value = azurerm_container_registry.acr.name
}

output "resource_group" {
  value = azurerm_resource_group.rg.name
}

output "app_name" {
  value = azurerm_container_app.api.name
}
