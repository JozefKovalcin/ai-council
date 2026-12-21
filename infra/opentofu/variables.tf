variable "namespace" {
  description = "Kubernetes namespace for AI Council platform resources."
  type        = string
  default     = "ai-council"

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.namespace))
    error_message = "namespace must be a valid Kubernetes DNS label."
  }
}

variable "environment" {
  description = "Deployment environment label (dev, staging, prod)."
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be one of: dev, staging, prod."
  }
}

variable "cpu_quota" {
  description = "Total CPU limit quota allocated to the namespace."
  type        = string
  default     = "4"
}

variable "memory_quota" {
  description = "Total memory limit quota allocated to the namespace."
  type        = string
  default     = "8Gi"
}

variable "max_pods" {
  description = "Maximum number of pods permitted in the namespace."
  type        = number
  default     = 12

  validation {
    condition     = var.max_pods >= 1 && var.max_pods <= 200
    error_message = "max_pods must be between 1 and 200."
  }
}

variable "ollama_url" {
  description = "Internal Ollama inference endpoint URL."
  type        = string
  default     = "http://mock-ollama:11434"
}

variable "max_cloud_calls_per_session" {
  description = "Hard cloud call cap exported in platform configuration."
  type        = number
  default     = 2

  validation {
    condition     = var.max_cloud_calls_per_session >= 0 && var.max_cloud_calls_per_session <= 10
    error_message = "max_cloud_calls_per_session must be between 0 and 10."
  }
}

variable "enable_cloud_codex" {
  description = "When false, NetworkPolicy denies outbound HTTPS egress to cloud endpoints."
  type        = bool
  default     = false
}

variable "enable_observability_stack" {
  description = "Install a lightweight Prometheus/Grafana Helm release inside the namespace."
  type        = bool
  default     = true
}

variable "otlp_endpoint" {
  description = "Optional OpenTelemetry OTLP HTTP endpoint for distributed tracing."
  type        = string
  default     = ""
}

variable "otlp_auth_header" {
  description = "Optional sensitive authorization header for the OTLP collector."
  type        = string
  default     = ""
  sensitive   = true
}
