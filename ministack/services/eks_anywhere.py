"""
EKS Anywhere backend for the EKS service (experimental, opt-in).

Selected with ``EKS_BACKEND=eksanywhere``. Runs ``eksctl anywhere create
cluster`` in a helper container with the host Docker socket mounted; the CLI
drives the Cluster API Docker provider (bootstrap kind cluster + workload
cluster), so one logical cluster is several containers on the host engine
rather than a single k3s container.

Trade-offs vs the default k3s backend (see README):
  - Real EKS Anywhere distribution: Cilium CNI, Cluster API, EKS-A CRDs.
  - Heavy: minutes per cluster; the admin machine officially wants 4 CPU /
    16 GB RAM / 30 GB disk.
  - No ECR registry mirror (#1054) and no cheap IdP restarts — runtime OIDC
    flags are a k3s-only feature.

The eksctl-anywhere binary is fetched inside the helper from the official
release manifest on first provision (same pull-on-first-use model as the k3s
image); resolve it once host-side and pass the URL in so the runner stays dumb.
"""

import logging
import os
import time

import yaml

from ministack.core import container_reaper
from ministack.core.persistence import STATE_DIR
from ministack.core.responses import apply_image_prefix

logger = logging.getLogger("eks")

# The runner only needs curl+tar to fetch the eksctl-anywhere release tarball
# (a static Go build) and exec it against the mounted Docker socket.
RUNNER_IMAGE = apply_image_prefix(os.environ.get("EKS_ANYWHERE_RUNNER_IMAGE", "alpine:3.20"))
RELEASE_MANIFEST_URL = os.environ.get(
    "EKS_ANYWHERE_RELEASE_MANIFEST",
    "https://anywhere-assets.eks.amazonaws.com/releases/eks-a/manifest.yaml",
)
BINARY_URL = os.environ.get("EKS_ANYWHERE_BINARY_URL", "")  # skips manifest resolution
CREATE_TIMEOUT = int(os.environ.get("EKS_ANYWHERE_CREATE_TIMEOUT", "1800"))
DELETE_TIMEOUT = int(os.environ.get("EKS_ANYWHERE_DELETE_TIMEOUT", "600"))
SUPPORTED_K8S_VERSIONS = [
    v.strip()
    for v in os.environ.get("EKS_ANYWHERE_KUBERNETES_VERSIONS", "1.31,1.32,1.33,1.34,1.35").split(",")
    if v.strip()
]

_binary_url_cache = None


def resolve_binary_url(manifest_text: str | None = None) -> str:
    """Return the linux amd64 eksctl-anywhere tarball URL from the release manifest."""
    global _binary_url_cache
    if BINARY_URL:
        return BINARY_URL
    if _binary_url_cache:
        return _binary_url_cache
    if manifest_text is None:
        import urllib.request

        with urllib.request.urlopen(RELEASE_MANIFEST_URL, timeout=30) as resp:
            manifest_text = resp.read().decode("utf-8", errors="replace")
    manifest = yaml.safe_load(manifest_text)
    latest = manifest["spec"]["latestVersion"]
    for rel in manifest["spec"]["releases"]:
        if rel.get("version") == latest:
            url = rel["eksABinary"]["linux"]["uri"]
            _binary_url_cache = url
            return url
    raise RuntimeError(f"release {latest} not found in {RELEASE_MANIFEST_URL}")


def _version_key(version: str):
    parts = []
    for p in str(version).split("."):
        try:
            parts.append(int(p))
        except ValueError:
            break
    return tuple(parts)


def map_kubernetes_version(requested: str) -> str:
    """Nearest supported EKS-A version: highest <= requested, else the lowest.

    EKS-A only ships specific Kubernetes versions; real EKS would accept e.g.
    1.30 but EKS-A's floor is higher, so an unsupported request degrades to the
    closest creatable version instead of failing CreateCluster.
    """
    if not SUPPORTED_K8S_VERSIONS:
        return str(requested)
    req = _version_key(requested)
    lower = [v for v in SUPPORTED_K8S_VERSIONS if _version_key(v) <= req]
    if lower:
        return max(lower, key=_version_key)
    return min(SUPPORTED_K8S_VERSIONS, key=_version_key)


def cluster_config_yaml(name: str, kubernetes_version: str) -> str:
    """Minimal Docker-provider cluster spec per the EKS-A getting-started doc.

    Authored host-side rather than running ``generate clusterconfig`` in the
    runner: the generated shape is stable across recent releases and this saves
    one round-trip through the Docker daemon.
    """
    return f"""apiVersion: anywhere.eks.amazonaws.com/v1alpha1
kind: Cluster
metadata:
  name: {name}
spec:
  clusterNetwork:
    cniConfig:
      cilium: {{}}
    pods:
      cidrBlocks:
        - 192.168.0.0/16
    services:
      cidrBlocks:
        - 10.96.0.0/12
  controlPlaneConfiguration:
    count: 1
  datacenterRef:
    kind: DockerDatacenterConfig
    name: {name}
  externalEtcdConfiguration:
    count: 1
  kubernetesVersion: "{kubernetes_version}"
  managementCluster:
    name: {name}
  workerNodeGroupConfigurations:
    - count: 1
      name: md-0
---
apiVersion: anywhere.eks.amazonaws.com/v1alpha1
kind: DockerDatacenterConfig
metadata:
  name: {name}
spec: {{}}
"""


def workdir(name: str, region: str) -> str:
    """Host directory holding the cluster spec + artifacts, bind-mounted at /work."""
    path = os.path.join(STATE_DIR, "eks-anywhere", region, name)
    os.makedirs(path, exist_ok=True)
    return path


def _kubeconfig_path(name: str, base_dir: str) -> str:
    return os.path.join(base_dir, name, f"{name}-eks-a-cluster.kubeconfig")


def parse_kubeconfig(text: str) -> dict:
    """Extract the two fields DescribeCluster needs from an eks-a kubeconfig."""
    cfg = yaml.safe_load(text)
    cluster = (cfg.get("clusters") or [{}])[0].get("cluster") or {}
    return {
        "endpoint": cluster.get("server", ""),
        "ca_data": cluster.get("certificate-authority-data", ""),
    }


def _runner_script(binary_url: str, verb: str, name: str) -> str:
    fetch = (
        f'curl -fsSL "{binary_url}" | tar xz -C /usr/local/bin eksctl-anywhere\n'
        if binary_url
        else ""
    )
    ensure = f'[ -x /usr/local/bin/eksctl-anywhere ] || {{\n  {fetch}  true\n}}\n' if fetch else ""
    return (
        "set -e\n"
        f"{ensure}"
        "cd /work\n"
        f'exec eksctl-anywhere {verb} cluster -f "{name}.yaml" -v 4\n'
    )


def provision(client, *, name: str, region: str, requested_version: str) -> dict:
    """Create the cluster via eksctl-anywhere; blocks until the apiserver is up.

    Returns ``{"docker_id", "endpoint", "ca_data", "kubernetes_version"}``.
    Raises RuntimeError with the runner's log tail on failure so the caller can
    fall back to the mock endpoint exactly like the k3s path does.
    """
    base_dir = workdir(name, region)
    k8s_version = map_kubernetes_version(requested_version or "")
    with open(os.path.join(base_dir, f"{name}.yaml"), "w") as f:
        f.write(cluster_config_yaml(name, k8s_version))

    binary_url = resolve_binary_url()
    helper_name = f"ministack-eks-anywhere-{region}-{name}"
    container = client.containers.run(
        image=RUNNER_IMAGE,
        command=["sh", "-c", _runner_script(binary_url, "create", name)],
        detach=True,
        name=helper_name,
        working_dir="/work",
        environment={"EKA_BIN_URL": binary_url},
        volumes={
            "/var/run/docker.sock": {"bind": "/var/run/docker.sock"},
            base_dir: {"bind": "/work"},
        },
        labels=container_reaper.own_labels(
            "eks", cluster_name=name, region=region, backend="eks-anywhere"
        ),
    )

    kubeconfig = _kubeconfig_path(name, base_dir)
    deadline = time.time() + CREATE_TIMEOUT
    while time.time() < deadline:
        if os.path.exists(kubeconfig):
            try:
                with open(kubeconfig) as f:
                    parsed = parse_kubeconfig(f.read())
                if parsed["endpoint"] and parsed["ca_data"]:
                    container.reload()
                    return {
                        "docker_id": container.id,
                        "endpoint": parsed["endpoint"],
                        "ca_data": parsed["ca_data"],
                        "kubernetes_version": k8s_version,
                    }
            except Exception:
                pass
        container.reload()
        if container.status in ("exited", "dead"):
            tail = _log_tail(container)
            raise RuntimeError(f"eksctl-anywhere exited early: {tail}")
        time.sleep(5)
    tail = _log_tail(container)
    raise RuntimeError(f"eksctl-anywhere timed out after {CREATE_TIMEOUT}s: {tail}")


def _log_tail(container, lines: int = 40) -> str:
    try:
        out = container.logs(tail=lines).decode("utf-8", errors="replace")
        return out.strip()[-2000:]
    except Exception:
        return "<no logs>"

def _find_spec_dir(name: str) -> str | None:
    """Locate the cluster's workdir across regions: STATE_DIR/eks-anywhere/{region}/{name}."""
    root = os.path.join(STATE_DIR, "eks-anywhere")
    if not os.path.isdir(root):
        return None
    for entry in sorted(os.listdir(root)):
        candidate = os.path.join(root, entry, name)
        if os.path.isfile(os.path.join(candidate, f"{name}.yaml")):
            return candidate
    return None


def delete(client, name: str) -> None:
    """Best-effort teardown: run the EKS-A delete flow, then sweep leftovers.

    Child containers are created by Cluster API/kind on the host engine and do
    not carry MiniStack labels, so they are matched by name substring (CAPD and
    kind both embed the cluster name in container names).
    """
    if client is None:
        return
    spec_dir = _find_spec_dir(name)

    # 1) polite path: let eksctl-anywhere tear down CAPI-managed containers
    if spec_dir:
        try:
            binary_url = resolve_binary_url()
            runner = client.containers.run(
                image=RUNNER_IMAGE,
                command=["sh", "-c", _runner_script(binary_url, "delete", name)],
                detach=True,
                name=f"ministack-eks-anywhere-del-{name}",
                working_dir="/work",
                environment={"EKA_BIN_URL": binary_url},
                volumes={
                    "/var/run/docker.sock": {"bind": "/var/run/docker.sock"},
                    spec_dir: {"bind": "/work"},
                },
                labels=container_reaper.own_labels("eks", cluster_name=name, backend="eks-anywhere"),
            )
            deadline = time.time() + DELETE_TIMEOUT
            while time.time() < deadline:
                runner.reload()
                if runner.status in ("exited", "dead"):
                    break
                time.sleep(5)
            try:
                runner.remove(v=True, force=True)
            except Exception:
                pass
        except Exception as e:
            logger.warning("EKS Anywhere: delete flow failed for %s: %s", name, e)

    # 2) sweep: helper containers + any child container embedding the cluster name
    for c in client.containers.list(all=True):
        try:
            cname = c.name
            owned = cname.startswith("ministack-eks-anywhere") or f"{name}-" in cname or cname == name
            if not owned:
                continue
            c.stop(timeout=5)
            c.remove(v=True, force=True)
            logger.info("EKS Anywhere: removed container %s for cluster %s", cname, name)
        except Exception:
            pass


def teardown_all(client, cluster_names: list[str]) -> None:
    """reset()-time sweep: remove every helper plus each known cluster's children."""
    if client is None:
        return
    for name in cluster_names:
        delete(client, name)
    for c in client.containers.list(all=True, filters={"label": "ministack=eks"}):
        try:
            if (c.labels or {}).get("backend") != "eks-anywhere":
                continue
            c.stop(timeout=5)
            c.remove(v=True, force=True)
        except Exception:
            pass
