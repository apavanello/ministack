output "cluster_name" {
  value = aws_eks_cluster.this.name
}

output "nodegroup_status" {
  value = aws_eks_node_group.workers.status
}

output "addon_arn" {
  description = "Addon ARN (lifecycle status is metadata-only on MiniStack)."
  value       = aws_eks_addon.coredns.arn
}

output "access_entry_arn" {
  value = aws_eks_access_entry.admin.access_entry_arn
}
