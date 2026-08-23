variable "region" {
  type    = string
  default = "us-east-1"
}

variable "ministack_endpoint" {
  type    = string
  default = "http://localhost:4566"
}

variable "cluster_name" {
  type    = string
  default = "tf-eksa-oidc"
}

variable "kubernetes_version" {
  type    = string
  default = "1.36"
}

variable "idp_name" {
  description = "Name of the OIDC identity provider configuration."
  type        = string
  default     = "ministack-oidc"
}

variable "issuer_url" {
  description = <<-DESC
    OIDC issuer URL. EKS-A CRD validation REJECTS non-HTTPS issuers at apply time
    ("OIDCConfig issuerUrl should have HTTPS scheme") even though MiniStack's
    default gateway is plain HTTP — point this at any https URL or run the server
    with USE_SSL=1. Token validation is lazy: the apiserver only fetches JWKS
    when a token is presented.
  DESC
  type        = string
  default     = "https://host.docker.internal:4566/oidc"

  validation {
    condition     = startswith(var.issuer_url, "https://")
    error_message = "EKS-A requires an HTTPS issuer URL (see docs/eks-anywhere.md, section OIDC)."
  }
}

variable "client_id" {
  description = "Audience (client id) the apiserver accepts in token payloads."
  type        = string
  default     = "sts-web"
}
