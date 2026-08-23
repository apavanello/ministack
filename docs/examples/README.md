# Terraform Examples — MiniStack EKS with the EKS Anywhere Backend

Terraform configs that drive MiniStack's EKS API with `EKS_BACKEND=eksanywhere` —
i.e. every cluster below is a **real EKS Anywhere** cluster (Cilium, Cluster API,
EKS-A CRDs) provisioned on the host Docker engine, not a mock.

Implementation details and live-verified constraints live in
[`docs/eks-anywhere.md`](../eks-anywhere.md).

## Prerequisites

| Requirement | Notes |
|---|---|
| MiniStack running with the eks-a backend | `EKS_BACKEND=eksanywhere ministack` |
| Docker engine reachable | socket access; official floor 4 CPU / 16 GB RAM / 30 GB disk |
| Terraform ≥ 1.5 | examples use AWS provider ~> 5.0 |
| First-run patience | ~10 min per create + multi-GB image pulls (kind/CAPD/Cilium) |

## How the provider wiring works

MiniStack is a drop-in LocalStack replacement: the standard `hashicorp/aws`
provider pointed at the gateway with validation skips:

```hcl
provider "aws" {
  access_key = "test"
  secret_key = "test"
  region     = var.region

  endpoints {
    eks = var.ministack_endpoint
    iam = var.ministack_endpoint
    sts = var.ministack_endpoint
  }

  skip_credentials_validation = true
  skip_metadata_api_check     = true
  skip_requesting_account_id  = true
}
```

`EKS_BACKEND` is a **server-side** env var — Terraform never selects the backend;
it just talks to whichever backend the server is running.

## Examples

### 1. [`eks-anywhere-basic`](eks-anywhere-basic/) — cluster lifecycle

IAM role → `aws_eks_cluster`. Exercises the async contract: `CreateCluster`
returns `CREATING` immediately, the provider polls `DescribeCluster` until
`ACTIVE`, and the CA comes from the kubeadm control-plane container. Also shows
version degradation (request outside the bundle set downgrades; the output
reports what actually runs).

```bash
cd docs/examples/eks-anywhere-basic
terraform init && terraform apply      # plan shows ~10m — expected, it's real
kubectl --kubeconfig "$(terraform output -raw kubeconfig_path)" get ns
terraform destroy                      # runs the eks-a delete flow + sweep
```

### 2. [`eks-anywhere-oidc`](eks-anywhere-oidc/) — OIDC identity provider

Cluster + `aws_eks_identity_provider_config`. Exercises the runtime config path:
the association rewrites the cluster spec with an `OIDCConfig` document and
applies it via `eksctl anywhere upgrade cluster` — Cluster API rolls the control
plane and kube-apiserver comes back up carrying the `--oidc-*` flags. The
resource only reports ACTIVE when that upgrade succeeded.

The `issuer_url` variable carries a `validation` block enforcing HTTPS because
EKS-A CRD validation rejects anything else at apply time.

Verify after apply:

```bash
kubectl --kubeconfig ... -n kube-system get pod -l component=kube-apiserver \
  -o json | grep -o 'oidc-[a-z-]*=[^"]*'
# --oidc-client-id=... --oidc-issuer-url=https://... --oidc-username-claim=sub
```

### 3. [`eks-anywhere-addons`](eks-anywhere-addons/) — full management plane

Cluster + node group + addon + access entry + tags. These are API-complete
metadata on MiniStack (both backends); real workers come from the eks-a spec's
`workerNodeGroupConfigurations`. Purpose: schema parity so Terraform modules
written against actual AWS EKS apply unchanged.

```bash
cd docs/examples/eks-anywhere-addons
terraform init && terraform apply
```

## What each example tests

| Example | API actions exercised | Backend code path |
|---|---|---|
| basic | CreateCluster, DescribeCluster polling, TagResource, ListTagsForResource | `provision()` — runner bootstrap, spec authoring, kubeconfig watch, control-plane CA extraction |
| oidc | everything above + AssociateIdentityProviderConfig, DescribeIdentityProviderConfig | `apply_identity_providers()` — spec rewrite, `eksctl anywhere upgrade`, CRD validation, CAPI control-plane roll |
| addons | + CreateNodegroup/DescribeNodegroup, CreateAddon/DescribeAddon, CreateAccessEntry | management-plane metadata shared by both backends |

All three also exercise teardown on `destroy`: the eks-a delete flow, the
container sweep (`ministack-eks-anywhere*`, `eksa_*`, `{cluster}-*`) and workdir
removal — no orphans should survive a clean destroy.

## Caveats

- Versions outside the creatable set degrade to the nearest supported one;
  extended-support versions (1.30–1.32 as of v0.26.x) fail without an enterprise
  license token — the server logs an upfront warning listing free versions.
- OIDC issuer URLs must be HTTPS (CRD-enforced).
- No ECR registry mirror on this backend (#1054): pods can't pull through local ECR.
- Don't run two examples concurrently unless RAM allows two clusters (~4 GB each).
