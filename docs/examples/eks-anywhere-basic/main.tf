# Minimal real EKS Anywhere cluster through MiniStack.
#
# CreateCluster returns immediately (status CREATING) while the eks-a backend
# provisions bootstrap + workload clusters on the host Docker engine; the AWS
# provider polls DescribeCluster until ACTIVE. Expect ~10 minutes and multi-GB
# image pulls on first run — this is real EKS Anywhere, not a mock.

resource "aws_iam_role" "cluster" {
  name = "${var.cluster_name}-cluster-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "eks.amazonaws.com" }
        Action    = "sts:AssumeRole"
      },
    ]
  })
}

# Metadata for the API surface; MiniStack's IAM stores it without enforcement.
resource "aws_iam_role_policy_attachment" "cluster_policy" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
}

resource "aws_eks_cluster" "this" {
  name     = var.cluster_name
  role_arn = aws_iam_role.cluster.arn
  version  = var.kubernetes_version

  vpc_config {
    subnet_ids              = ["subnet-1"]
    endpoint_public_access  = true
    endpoint_private_access = false
  }

  tags = {
    managed-by = "terraform"
    backend    = "eks-anywhere"
  }

  depends_on = [aws_iam_role_policy_attachment.cluster_policy]
}
