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
  default = "tf-eksa-mgmt"
}

variable "kubernetes_version" {
  type    = string
  default = "1.36"
}

variable "principal_arn" {
  description = "IAM principal for the access entry (metadata on MiniStack)."
  type        = string
  default     = "arn:aws:iam::000000000000:role/admin"
}
