output "cluster_name" {
  value = aws_eks_cluster.this.name
}

output "identity_provider_name" {
  value = aws_eks_identity_provider_config.ministack_oidc.oidc[0].identity_provider_config_name
}

output "oidc_issuer_url" {
  value = aws_eks_identity_provider_config.ministack_oidc.oidc[0].issuer_url
}

output "verify_command" {
  description = "Confirm the apiserver actually carries the OIDC flags after the upgrade."
  value       = "kubectl --kubeconfig /tmp/ministack-state/eks-anywhere/${var.region}/${var.cluster_name}/${var.cluster_name}/${var.cluster_name}-eks-a-cluster.kubeconfig -n kube-system get pod -l component=kube-apiserver -o json | grep -o 'oidc-[a-z-]*=[^\"]*'"
}
