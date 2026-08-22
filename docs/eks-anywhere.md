# EKS Anywhere Backend — Implementation Notes

How MiniStack provisions **real [EKS Anywhere](https://anywhere.eks.amazonaws.com)** clusters
behind its EKS API surface (`EKS_BACKEND=eksanywhere`), what was learned by running it,
and every workaround for the constraints that only surface mid-provision.

Default backend remains **k3s** (one 75 MB container per cluster). Everything here applies
only when `EKS_BACKEND=eksanywhere` is set.

---

## 1. Architecture

One logical cluster = several containers on the host Docker engine:

| Container | Role |
|---|---|
| `ministack-eks-anywhere-{region}-{name}` | Runner: fetches CLIs, invokes eksctl-anywhere |
| `eksa_<timestamp>` | eks-a's own long-running tool containers (cli-tools image) |
| `{name}-<hash>` | kubeadm control-plane node |
| `{name}-etcd-*` | external etcd |
| `{name}-lb` | apiserver load balancer |
| `{name}-md-0-*` | worker node(s) |

```
MiniStack (host process)
  │  authors {name}.yaml spec host-side, then runs:
  ▼
Runner container (docker:29.7-cli, docker.sock mounted, CWD = host-path-mirrored workdir)
  │  wget eksctl + eksctl-anywhere (sha256-verified) → exec against socket
  ▼
eksctl anywhere create cluster ──spawns──▶ eks-a tool containers + CAPD/kind nodes
  │  writes {workdir}/{name}/{name}-eks-a-cluster.kubeconfig when done
  ▼
MiniStack polls the kubeconfig → endpoint from `server:` → CA from control-plane container
```

### Code layout

- `ministack/services/eks_anywhere.py` — the whole backend: spec authoring, runner script,
  provision/upgrade/delete flows, version calendar, support tiers, memory watch.
- `ministack/services/eks.py` — API surface unchanged since the k3s days. Backend branches:
  `_bg_start` (create), `_restart_k3s` (IdP apply), `_delete_cluster`, `reset`,
  `_collect_oidc_eksa_specs`. Everything else (nodegroups, addons, access entries, tags) is
  metadata shared by both backends.
- `tests/test_eks.py` — unit tests (fakes, no Docker needed for the eksa sections).
- `tests/test_eks_anywhere_itest.py` — **opt-in** full-lifecycle test against real Docker
  (`MINISTACK_EKSANYWHERE_ITEST=1`; ~10 min, multi-GB pulls).

## 2. Provisioning flow (`provision()`)

1. **Spec authored host-side** — `cluster_config_yaml()` writes the documented minimal
   Docker-provider config (`Cluster` + `DockerDatacenterConfig`). Skipping
   `generate clusterconfig` saves a daemon round-trip; the shape is stable across releases.
2. **Binary resolution once per process** (`resolve_binary()`) — reads the official release
   manifest (`EKS_ANYWHERE_RELEASE_MANIFEST`), picks `spec.latestVersion`'s
   `eksABinary.linux.{uri,sha256}`. `EKS_ANYWHERE_BINARY_URL` (+`_SHA256`) overrides for
   air-gapped runs.
3. **Runner container** (`docker:29.7-cli` default): busybox `wget` fetches both tarballs,
   `sha256sum -c` verifies the plugin tarball, extraction drops binaries into
   `/usr/local/bin`, then `eksctl anywhere create cluster -f "{name}.yaml" -v 4`.
   Artifacts are `chmod -R a+rwX` afterwards (see §4.7).
4. **Watch loop** (5 s poll, `EKS_ANYWHERE_CREATE_TIMEOUT` default 1800 s): waits for the
   generated kubeconfig at `{STATE_DIR}/eks-anywhere/{region}/{name}/{name}/{name}-eks-a-cluster.kubeconfig`.
   On container exit the kubeconfig is re-read once more — eks-a writes it in the same
   window as exit (this race caused the first false fallback).
5. **Result**: `endpoint` straight from the kubeconfig `server:` URL (kind-style port
   mapping on host loopback — host-reachable as-is); CA extracted separately (§4.6);
   `DescribeCluster.certificateAuthority.data` = base64(PEM).
6. **Failure sweep**: a definitive eksctl failure (exited with no valid kubeconfig) removes
   the runner + name-matched children before raising — the caller falls back to the mock
   endpoint exactly like the k3s path. Timeouts do *not* sweep: ambiguous, the cluster may
   be healthy on a slow machine.

## 3. OIDC identity providers (`apply_identity_providers()`)

Real AWS semantics preserved end to end:

- `AssociateIdentityProviderConfig` stores the record (`CREATING`) and returns an
  `IdentityProviderConfigUpdate` InProgress immediately; the cluster stays `ACTIVE`.
- A background thread regenerates the spec with `OIDCConfig` documents +
  `identityProviderRefs` (issuerUrl, clientId, optional username/groups claims and
  prefixes) and runs `eksctl anywhere upgrade cluster -f "{name}.yaml"`.
- Verified live (v0.26.1, K8s 1.36): Cluster API **rolls the control-plane node** and the
  new `kube-apiserver` comes up carrying
  `--oidc-issuer-url / --oidc-client-id / --oidc-username-claim`.
- Disassociation re-applies the same flow with the remaining IdP set (docs removed).
- Configs reach `ACTIVE` **only on successful apply**; failures keep them `CREATING` and log
  the runner tail — reporting ACTIVE on a broken trust config would be worse than honest
  latency.
- Constraint inherited from EKS-A CRD validation: **issuerUrl must be HTTPS**
  (`http://...` fails with `OIDCConfig issuerUrl should have HTTPS scheme`). With a plain-HTTP
  gateway (`USE_SSL=0`) point the issuer at any https URL or enable TLS — token *validation*
  happens lazily, but the CRD check is strict at apply time.

## 4. Live-discovered constraints (each cost a provisioning cycle)

| # | Symptom | Root cause | Workaround in code |
|---|---|---|---|
| 1 | `unable to retrieve version. Please use the 'eksctl anywhere' command` | v0.26.x plugin refuses to run standalone | Fetch parent `eksctl` too; invoke as `eksctl anywhere ...` (`EKS_ANYWHERE_EKSCTL_URL`) |
| 2 | `exec: "docker": executable file not found` | eks-a shells out to the docker **CLI** for validations | Runner image is `docker:29.7-cli`, not plain alpine |
| 3 | `dial unix /var/run/docker.sock: connect: no such file or directory` | `docker:cli` images default `DOCKER_HOST=tcp://docker:2375` | Explicit `DOCKER_HOST=unix:///var/run/docker.sock` in runner env |
| 4 | `open eksa-smoke/generated/kind_tmp.yaml: no such file or directory` | eks-a spawns tool containers bind-mounting the workdir **by absolute path**; a `/work` mount doesn't exist on the host | Mount the workdir at its own host path (`working_dir=base_dir`, volume `base_dir:base_dir`) |
| 5 | `tar: eksctl-anywhere: not found in archive` | Release tarball members carry a `./` prefix | Extract whole archive, never by member name |
| 6 | `DescribeCluster` CA empty despite ACTIVE cluster | Docker-provider kubeconfig sets `insecure-skip-tls-verify`, **no CA payload** | Extract `/etc/kubernetes/pki/ca.crt` from the kubeadm control-plane child (`_extract_control_plane_ca`) |
| 7 | Watcher can't read the kubeconfig (Permission denied) | eks-a writes artifacts `root:root 600` into the bind mount | Runner ends with `chmod -R a+rwX` on the workdir |
| 8 | Second apply: `409 Conflict, container name already in use` | Exited upgrade helper kept the fixed name | `finally: container.remove(...)` on every upgrade/create path |
| 9 | Re-create after delete: `old cluster config file exists under <name>` | eks-a refuses a same-name spec on disk | Delete removes the workdir and prunes empty parents |

## 5. Kubernetes version matrix & licensing

- Creatable versions come from the release bundles (v0.26.x ships **1.30–1.36**);
  override with `EKS_ANYWHERE_KUBERNETES_VERSIONS`. Requests outside the set degrade to the
  nearest supported version and `DescribeCluster.version` reflects reality.
- Support tier is **computed, not hardcoded**: `_K8S_EKSA_RELEASE_YM` holds immutable
  release dates from the EKS-A lifecycle doc; standard ("community") support = release +
  14 months. Past that, creation requires an enterprise license token and `CreateCluster`
  warns upfront with the currently-free versions instead of failing ten minutes in.
  As of 2026-08-22: free = 1.33–1.36, license required = 1.30–1.32.

## 6. Teardown semantics

- `DeleteCluster`: polite path first (`eksctl anywhere delete cluster`, bounded by
  `EKS_ANYWHERE_DELETE_TIMEOUT`), then `_sweep_containers()` force-removes anything named
  `ministack-eks-anywhere*`, `eksa_*` (only our runner ever creates those), `{name}-*` or
  `{name}` — finally the workdir is removed and empty parents pruned.
- `reset()` sweeps helpers by label (`ministack=eks`, `backend=eks-anywhere`) plus each
  known cluster's children. Orphaned children of a *crashed* MiniStack have no labels and
  no record — manual `docker rm` is the documented recovery.
- Provision timeouts deliberately don't sweep (ambiguous outcome); definitive failures do.

## 7. Resource profile & memory watch

Official floor for the admin machine: 4 CPU / 16 GB RAM / 30 GB disk. Measured steady state
for one healthy cluster: 4 running containers (~3–4 GB RAM). During provisioning the poll
loop logs available RAM each minute and warns below `EKS_ANYWHERE_MIN_FREE_MEM_GB`
(default 2) — an OOM kill mid-create silently destroys nodes and is the worst failure mode
to debug after the fact.

## 8. Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `EKS_BACKEND` | `k3s` | `k3s` \| `eksanywhere` \| `eks-anywhere` |
| `EKS_ANYWHERE_RUNNER_IMAGE` | `docker:29.7-cli` | Helper image; needs docker CLI + busybox wget/tar/sha256sum |
| `EKS_ANYWHERE_RELEASE_MANIFEST` | official URL | Release manifest for binary resolution |
| `EKS_ANYWHERE_BINARY_URL` / `_SHA256` | unset | Pin the plugin tarball (air-gap) |
| `EKS_ANYWHERE_EKSCTL_URL` | latest eksctl-io release | Parent CLI tarball |
| `EKS_ANYWHERE_KUBERNETES_VERSIONS` | `1.30,...,1.36` | Creatable set (bundle-derived) |
| `EKS_ANYWHERE_CREATE_TIMEOUT` | `1800` | Provision deadline (s) |
| `EKS_ANYWHERE_DELETE_TIMEOUT` | `600` | Delete-flow deadline (s) |
| `EKS_ANYWHERE_UPGRADE_TIMEOUT` | `900` | IdP upgrade deadline (s) |
| `EKS_ANYWHERE_MIN_FREE_MEM_GB` | `2` | Memory-watch warning floor |
| `MINISTACK_EKSANYWHERE_ITEST` | unset | `1` enables the real-cluster integration test |

## 9. Troubleshooting quick reference

| Message (runner/server logs) | Meaning | Fix |
|---|---|---|
| `OIDCConfig ... issuerUrl should have HTTPS scheme` | http issuer rejected at CRD validation | Use an https issuer (or TLS-enabled gateway) |
| `licenseToken is required for extended kubernetes support` | Targeted version past standard support | Pick a community version or supply an enterprise license |
| `409 ... name "/ministack-eks-anywhere-up-..." already in use` | Stale exited helper (pre-fix builds) | Remove it; current code self-cleans |
| `error reading file: open {name}/generated/kind_tmp.yaml` | Workdir not mirrored at host path | Only happens with modified runner mounts — keep `working_dir=base_dir` mirroring |
| `failed to validate docker ... tcp://docker:2375` | Image's `DOCKER_HOST` default leaked | Set `DOCKER_HOST=unix:///var/run/docker.sock` (built-in since this fix) |
| IdP stuck `CREATING` | Upgrade failed — check `WARNING [eks] failed applying OIDC config` tail | Usually CRD validation; correct the record and re-associate |

## 10. Known limitations

- No ECR registry mirror (#1054) — pods can't pull through local ECR on this backend.
- Nodegroups/addons/access entries remain metadata (identical to the k3s backend today).
- One OIDC IdP per cluster (real-AWS rule, enforced upstream by eks-a as well).
- Extended-support versions need a paid license; there is no license-token plumbing here.
