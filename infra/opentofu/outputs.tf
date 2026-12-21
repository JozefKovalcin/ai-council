output "namespace" {
  description = "Provisioned Kubernetes namespace."
  value       = kubernetes_namespace_v1.ai_council.metadata[0].name
}

output "platform_config_map" {
  description = "Name of the platform ConfigMap with routing and budget guardrails."
  value       = kubernetes_config_map_v1.platform_config.metadata[0].name
}

output "cloud_egress_enabled" {
  description = "Whether outbound HTTPS cloud egress is allowed by NetworkPolicy."
  value       = var.enable_cloud_codex
}

output "observability_release_name" {
  description = "Helm release name when enable_observability_stack is true."
  value       = length(helm_release.observability) > 0 ? helm_release.observability[0].name : null
}
