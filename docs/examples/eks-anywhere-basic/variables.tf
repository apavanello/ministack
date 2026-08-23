variable "region" {
  description = "Region MiniStack advertises (MINISTACK_REGION on the server)."
  type        = string
  default     = "us-east-1"
}

variable "ministack_endpoint" {
  description = "MiniStack gateway URL."
  type        = string
  default     = "http://localhost:4566"
}

variable "cluster_name" {
  description = "EKS cluster name. Also names every container the eks-a backend spawns."
  type        = string
  default     = "tf-eksa-basic"
}

variable "kubernetes_version" {
  description = <<-DESC
    Requested Kubernetes version. The eks-a backend only ships specific versions
    (v0.26.x bundles: 1.30-1.36); requests outside the set degrade to the nearest
    supported one and DescribeCluster.version reports what actually runs.
  DESC
  type        = string
  default     = "1.36"
}
