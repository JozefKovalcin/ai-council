locals {
  common_labels = {
    "app.kubernetes.io/part-of" = "ai-council"
    "ai-council.io/environment" = var.environment
    "ai-council.io/managed-by"  = "opentofu"
  }
}

resource "kubernetes_namespace_v1" "ai_council" {
  metadata {
    name = var.namespace
    labels = merge(local.common_labels, {
      "pod-security.kubernetes.io/enforce" = "restricted"
      "pod-security.kubernetes.io/audit"   = "restricted"
      "pod-security.kubernetes.io/warn"    = "restricted"
    })
  }
}

resource "kubernetes_resource_quota_v1" "ai_council" {
  metadata {
    name      = "ai-council-quota"
    namespace = kubernetes_namespace_v1.ai_council.metadata[0].name
    labels    = local.common_labels
  }

  spec {
    hard = {
      "limits.cpu"      = var.cpu_quota
      "limits.memory"   = var.memory_quota
      "pods"            = tostring(var.max_pods)
      "requests.cpu"    = "2"
      "requests.memory" = "4Gi"
    }
  }
}

resource "kubernetes_limit_range_v1" "ai_council" {
  metadata {
    name      = "ai-council-defaults"
    namespace = kubernetes_namespace_v1.ai_council.metadata[0].name
    labels    = local.common_labels
  }

  spec {
    limit {
      type = "Container"
      default = {
        cpu    = "500m"
        memory = "512Mi"
      }
      default_request = {
        cpu    = "100m"
        memory = "192Mi"
      }
    }
  }
}

resource "kubernetes_config_map_v1" "platform_config" {
  metadata {
    name      = "ai-council-platform-config"
    namespace = kubernetes_namespace_v1.ai_council.metadata[0].name
    labels    = local.common_labels
  }

  data = {
    AI_COUNCIL_OLLAMA_URL       = var.ollama_url
    AI_COUNCIL_MAX_CLOUD_CALLS  = tostring(var.max_cloud_calls_per_session)
    AI_COUNCIL_CLOUD_ENABLED    = tostring(var.enable_cloud_codex)
    OTEL_EXPORTER_OTLP_ENDPOINT = var.otlp_endpoint
  }
}

resource "kubernetes_secret_v1" "otlp_auth" {
  count = var.otlp_auth_header != "" ? 1 : 0

  metadata {
    name      = "ai-council-otlp-auth"
    namespace = kubernetes_namespace_v1.ai_council.metadata[0].name
    labels    = local.common_labels
  }

  type = "Opaque"
  data = {
    OTEL_EXPORTER_OTLP_HEADERS = var.otlp_auth_header
  }
}

resource "kubernetes_network_policy_v1" "egress_guard" {
  metadata {
    name      = "ai-council-egress-guard"
    namespace = kubernetes_namespace_v1.ai_council.metadata[0].name
    labels    = local.common_labels
  }

  spec {
    pod_selector {
      match_labels = {
        "app.kubernetes.io/name" = "ai-council"
      }
    }

    policy_types = ["Ingress", "Egress"]

    ingress {
      ports {
        protocol = "TCP"
        port     = "8765"
      }
    }

    egress {
      to {
        namespace_selector {}
        pod_selector {
          match_labels = {
            "k8s-app" = "kube-dns"
          }
        }
      }
      ports {
        protocol = "UDP"
        port     = "53"
      }
      ports {
        protocol = "TCP"
        port     = "53"
      }
    }

    egress {
      to {
        pod_selector {
          match_labels = {
            "app.kubernetes.io/name" = "mock-ollama"
          }
        }
      }
      ports {
        protocol = "TCP"
        port     = "11434"
      }
    }

    dynamic "egress" {
      for_each = var.enable_cloud_codex ? [1] : []
      content {
        ports {
          protocol = "TCP"
          port     = "443"
        }
      }
    }
  }
}

resource "helm_release" "observability" {
  count = var.enable_observability_stack ? 1 : 0

  name       = "ai-council-observability"
  namespace  = kubernetes_namespace_v1.ai_council.metadata[0].name
  repository = "https://prometheus-community.github.io/helm-charts"
  chart      = "kube-prometheus-stack"
  version    = "69.8.2"

  set {
    name  = "alertmanager.enabled"
    value = "false"
  }
  set {
    name  = "prometheus.prometheusSpec.retention"
    value = "7d"
  }
  set {
    name  = "grafana.adminPassword"
    value = ""
  }
  set {
    name  = "grafana.env.GF_AUTH_ANONYMOUS_ENABLED"
    value = "true"
  }
  set {
    name  = "grafana.env.GF_AUTH_ANONYMOUS_ORG_ROLE"
    value = "Viewer"
  }
}
