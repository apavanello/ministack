output "cluster_name" {
  value = aws_eks_cluster.this.name
}

output "cluster_status" {
  value = aws_eks_cluster.this.status
}

output "cluster_version" {
  description = "Version actually creatable on EKS Anywhere (may differ from the request)."
  value       = aws_eks_cluster.this.version
}

output "cluster_endpoint" {
  description = "kube-apiserver URL published by the kind-style port mapping."
  value       = aws_eks_cluster.this.endpoint
}

output "cluster_ca" {
  value     = aws_eks_cluster.this.certificate_authority[0].data
  sensitive = true
}

output "kubeconfig_path" {
  description = "Generated kubeconfig on the MiniStack host; usable with kubectl directly."
  value       = "/tmp/ministack-state/eks-anywhere/${var.region}/${var.cluster_name}/${var.cluster_name}/${var.cluster_name}-eks-a-cluster.kubeconfig"
}
