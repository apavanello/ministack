# EKS Anywhere cluster + OIDC identity provider, applied for real.
#
# AssociateIdentityProviderConfig rewrites the cluster spec with an OIDCConfig
# document and runs `eksctl anywhere upgrade cluster` in the background: Cluster
# API rolls the control-plane node and kube-apiserver comes back up carrying
# --oidc-issuer-url/--oidc-client-id/--oidc-username-claim. The cluster stays
# ACTIVE throughout and the data plane keeps running (matches real AWS).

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

resource "aws_iam_role_policy_attachment" "cluster_policy" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
}

resource "aws_eks_cluster" "this" {
  name     = var.cluster_name
  role_arn = aws_iam_role.cluster.arn
  version  = var.kubernetes_version

  vpc_config {
    subnet_ids             = ["subnet-1"]
    endpoint_public_access = true
  }

  depends_on = [aws_iam_role_policy_attachment.cluster_policy]
}

# Waits until the background eks-a upgrade finishes; configs only report ACTIVE
# when the upgrade succeeded (failures keep CREATING and log the runner tail).
resource "aws_eks_identity_provider_config" "ministack_oidc" {
  cluster_name = aws_eks_cluster.this.name

  oidc {
    identity_provider_config_name = var.idp_name
    issuer_url                    = var.issuer_url
    client_id                     = var.client_id
    username_claim                = "sub"
  }
}
