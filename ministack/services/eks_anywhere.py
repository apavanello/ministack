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

The eksctl/eksctl-anywhere binaries are fetched inside the runner from their
official releases (the plugin's tarball sha256 is verified against the release
manifest) — same pull-on-first-use model as the k3s image.
"""

import base64
import calendar
import datetime
import logging
import os
import time

import yaml

from ministack.core import container_reaper
from ministack.core.persistence import STATE_DIR
from ministack.core.responses import apply_image_prefix

logger = logging.getLogger("eks")

# The runner needs: the docker CLI (eksctl-anywhere shells out to it for
# validations), plus busybox wget/tar/sha256sum to fetch and verify the
# eksctl/eksctl-anywhere release tarballs. docker's official CLI image is
# alpine-based and ships all four.
RUNNER_IMAGE = apply_image_prefix(os.environ.get("EKS_ANYWHERE_RUNNER_IMAGE", "docker:29.7-cli"))
RELEASE_MANIFEST_URL = os.environ.get(
    "EKS_ANYWHERE_RELEASE_MANIFEST",
    "https://anywhere-assets.eks.amazonaws.com/releases/eks-a/manifest.yaml",
)
BINARY_URL = os.environ.get("EKS_ANYWHERE_BINARY_URL", "")  # skips manifest resolution
BINARY_SHA256 = os.environ.get("EKS_ANYWHERE_BINARY_SHA256", "")  # with BINARY_URL override
EKSCTL_BINARY_URL = os.environ.get(
    "EKS_ANYWHERE_EKSCTL_URL",
    "https://github.com/eksctl-io/eksctl/releases/latest/download/eksctl_Linux_amd64.tar.gz",
)
CREATE_TIMEOUT = int(os.environ.get("EKS_ANYWHERE_CREATE_TIMEOUT", "1800"))
DELETE_TIMEOUT = int(os.environ.get("EKS_ANYWHERE_DELETE_TIMEOUT", "600"))
# Evidence: v0.26.1 bundles manifest (anywhere-assets.eks.amazonaws.com/releases/bundles/124)
SUPPORTED_K8S_VERSIONS = [
    v.strip()
    for v in os.environ.get(
        "EKS_ANYWHERE_KUBERNETES_VERSIONS", "1.30,1.31,1.32,1.33,1.34,1.35,1.36"
    ).split(",")
    if v.strip()
]

# EKS-A Kubernetes release calendar (anywhere.eks.amazonaws.com/docs/concepts/
# support-versions/): standard ("community") support runs 14 months from the
# EKS-A release date; past that a version is extended-support and creation
# requires an enterprise license token. Release dates are immutable facts, so
# the tier is computed at call time instead of hardcoding lists that rot.
_K8S_EKSA_RELEASE_YM = {
    "1.29": (2024, 2),
    "1.30": (2024, 6),
    "1.31": (2024, 10),
    "1.32": (2025, 2),
    "1.33": (2025, 6),
    "1.34": (2025, 11),
    "1.35": (2026, 3),
    "1.36": (2026, 8),
}
STANDARD_SUPPORT_MONTHS = 14
CREATE_TIMEOUT = int(os.environ.get("EKS_ANYWHERE_CREATE_TIMEOUT", "1800"))
DELETE_TIMEOUT = int(os.environ.get("EKS_ANYWHERE_DELETE_TIMEOUT", "600"))
UPGRADE_TIMEOUT = int(os.environ.get("EKS_ANYWHERE_UPGRADE_TIMEOUT", "900"))

# Provisioning-time host memory floor (bytes); eks-a nodes + Cilium want real
# RAM and an OOM kill mid-create is the worst failure mode to debug.
MIN_FREE_MEM_BYTES = int(os.environ.get("EKS_ANYWHERE_MIN_FREE_MEM_GB", "2")) * (1024**3)

_binary_cache = None


def resolve_binary(manifest_text: str | None = None) -> dict:
    """Return ``{"url", "sha256"}`` for the linux amd64 eksctl-anywhere tarball.

    The release manifest publishes a sha256 per binary; the runner verifies the
    download against it before extracting.
    """
    global _binary_cache
    if BINARY_URL:
        return {"url": BINARY_URL, "sha256": BINARY_SHA256}
    if _binary_cache:
        return _binary_cache
    if manifest_text is None:
        import urllib.request

        with urllib.request.urlopen(RELEASE_MANIFEST_URL, timeout=30) as resp:
            manifest_text = resp.read().decode("utf-8", errors="replace")
    manifest = yaml.safe_load(manifest_text)
    latest = manifest["spec"]["latestVersion"]
    for rel in manifest["spec"]["releases"]:
        if rel.get("version") == latest:
            entry = rel["eksABinary"]["linux"]
            _binary_cache = {"url": entry["uri"], "sha256": entry.get("sha256", "")}
            return _binary_cache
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

    EKS-A only ships specific Kubernetes versions; a request below the floor
    (e.g. 1.29 against the v0.26.x set starting at 1.30) degrades to the
    closest creatable version instead of failing CreateCluster.
    """
    if not SUPPORTED_K8S_VERSIONS:
        return str(requested)
    req = _version_key(requested)
    lower = [v for v in SUPPORTED_K8S_VERSIONS if _version_key(v) <= req]
    if lower:
        return max(lower, key=_version_key)
    return min(SUPPORTED_K8S_VERSIONS, key=_version_key)


def _standard_support_cutoff(version: str):
    """Last day (date) of standard support for a Kubernetes version, or None
    when the version is not on the EKS-A release calendar."""
    ym = _K8S_EKSA_RELEASE_YM.get(str(version).strip())
    if ym is None:
        return None
    total = ym[0] * 12 + (ym[1] - 1) + STANDARD_SUPPORT_MONTHS
    end_y, end_m0 = divmod(total, 12)
    return datetime.date(end_y, end_m0 + 1, calendar.monthrange(end_y, end_m0 + 1)[1])


def in_standard_support(version: str, today: datetime.date | None = None) -> bool:
    """True when the version is community-supported (no license token needed).

    Unknown versions count as in-support — absence from the calendar must not
    produce a false license warning.
    """
    cutoff = _standard_support_cutoff(version)
    if cutoff is None:
        return True
    return (today or datetime.date.today()) <= cutoff


def extended_versions_in(supported=None, today: datetime.date | None = None) -> list[str]:
    """Supported versions currently under extended support (license required)."""
    today = today or datetime.date.today()
    return [v for v in (supported or SUPPORTED_K8S_VERSIONS) if not in_standard_support(v, today)]


def available_mem_bytes(path: str = "/proc/meminfo") -> int | None:
    """Host RAM available per MemAvailable; None where /proc doesn't exist."""
    try:
        with open(path) as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except Exception:
        pass
    return None


def cluster_config_yaml(
    name: str, kubernetes_version: str, identity_providers: list[dict] | None = None
) -> str:
    """Minimal Docker-provider cluster spec per the EKS-A getting-started doc.

    Authored host-side rather than running ``generate clusterconfig`` in the
    runner: the generated shape is stable across recent releases and this saves
    one round-trip through the Docker daemon.

    ``identity_providers`` carries MiniStack's IdP records ({"name", "issuerUrl",
    "clientId", optional claims}); each becomes an OIDCConfig document wired via
    ``identityProviderRefs``, so `eksctl anywhere upgrade cluster` configures the
    apiserver's OIDC flags for real.
    """
    idps = identity_providers or []
    refs = ""
    if idps:
        refs = "  identityProviderRefs:\n" + "".join(
            f"    - kind: OIDCConfig\n      name: {p['name']}\n" for p in idps
        )
    extra_docs = ""
    if idps:
        docs = []
        for p in idps:
            body = f"""---
apiVersion: anywhere.eks.amazonaws.com/v1alpha1
kind: OIDCConfig
metadata:
  name: {p["name"]}
spec:
  issuerUrl: {p["issuerUrl"]}
  clientId: {p["clientId"]}
"""
            for field in ("usernameClaim", "groupsClaim", "usernamePrefix", "groupsPrefix"):
                if p.get(field):
                    body += f"  {field}: {p[field]}\n"
            docs.append(body)
        extra_docs = "".join(docs)
    return f"""apiVersion: anywhere.eks.amazonaws.com/v1alpha1
kind: Cluster
metadata:
  name: {name}
spec:
{refs}  clusterNetwork:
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
{extra_docs}"""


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

def _runner_script(binary: dict, verb: str, name: str) -> str:
    """busybox-compatible fetch+verify+extract+run (alpine has no curl)."""
    fetch = (
        'wget -qO /tmp/eksctl.tar.gz "$EKA_EKSCTL_URL"\n'
        "tar xzf /tmp/eksctl.tar.gz -C /usr/local/bin\n"
        'wget -qO /tmp/eka.tar.gz "$EKA_BIN_URL"\n'
        '[ -z "$EKA_BIN_SHA256" ] || echo "$EKA_BIN_SHA256  /tmp/eka.tar.gz" | sha256sum -c -\n'
        # tarball members carry a "./" prefix — extracting by name fails to match
        "tar xzf /tmp/eka.tar.gz -C /usr/local/bin\n"
    )
    return (
        "set -e\n"
        f"{fetch}"
        # CWD is the host-path-mirrored workdir (set via working_dir=), so
        # eksctl-anywhere's own tool containers can bind-mount it by absolute
        # path. The plugin refuses to run standalone ("unable to retrieve
        # version"): it must be invoked through the parent eksctl CLI.
        f'eksctl anywhere {verb} cluster -f "{name}.yaml" -v 4\n'
        # eks-a artifacts land root:root 600 in the bind mount; open them so
        # the MiniStack process (and kubectl users) can read the kubeconfig
        "chmod -R a+rwX .\n"
    )


def provision(client, *, name: str, region: str, requested_version: str) -> dict:
    """Create the cluster via eksctl-anywhere; blocks until the apiserver is up.

    Returns ``{"docker_id", "endpoint", "ca_data", "kubernetes_version"}``.
    Raises RuntimeError with the runner's log tail on failure so the caller can
    fall back to the mock endpoint exactly like the k3s path does.
    """
    base_dir = workdir(name, region)
    k8s_version = map_kubernetes_version(requested_version or "")
    if not in_standard_support(k8s_version):
        logger.warning(
            "EKS Anywhere: Kubernetes %s is under EXTENDED support (standard ended %s) — "
            "creation fails without an enterprise license token; community-supported now: %s",
            k8s_version,
            _standard_support_cutoff(k8s_version),
            ", ".join(v for v in SUPPORTED_K8S_VERSIONS if in_standard_support(v)) or "none",
        )
    with open(os.path.join(base_dir, f"{name}.yaml"), "w") as f:
        f.write(cluster_config_yaml(name, k8s_version))

    binary = resolve_binary()
    helper_name = f"ministack-eks-anywhere-{region}-{name}"
    container = client.containers.run(
        image=RUNNER_IMAGE,
        command=["sh", "-c", _runner_script(binary, "create", name)],
        detach=True,
        name=helper_name,
        # eksctl-anywhere spawns its own tool containers (the cli-tools image)
        # bind-mounting the working directory by ABSOLUTE path. The mount point
        # must equal the host path, or the daemon resolves it against a
        # nonexistent host dir and generated files vanish.
        working_dir=base_dir,
        environment={
            "EKA_BIN_URL": binary["url"],
            "EKA_BIN_SHA256": binary["sha256"],
            "EKA_EKSCTL_URL": EKSCTL_BINARY_URL,
            # docker:cli images default DOCKER_HOST to tcp://docker:2375
            "DOCKER_HOST": "unix:///var/run/docker.sock",
        },
        volumes={
            "/var/run/docker.sock": {"bind": "/var/run/docker.sock"},
            base_dir: {"bind": base_dir},
        },
        labels=container_reaper.own_labels(
            "eks", cluster_name=name, region=region, backend="eks-anywhere"
        ),
    )

    kubeconfig = _kubeconfig_path(name, base_dir)

    def _read_kubeconfig() -> dict | None:
        """Parsed fields once the file exists and is complete, else None.

        The Docker-provider kubeconfig carries no certificate-authority-data
        (it sets insecure-skip-tls-verify) — only the endpoint is required
        here; the CA is pulled from the control plane below.
        """
        try:
            with open(kubeconfig) as f:
                parsed = parse_kubeconfig(f.read())
            return parsed if parsed["endpoint"] else None
        except Exception:
            # mid-write reads land here; the next poll retries
            return None
    def _result(parsed: dict) -> dict:
        # kubeconfig carries b64(PEM); the control-plane extractor returns raw
        # PEM — normalize to raw PEM here so DescribeCluster gets b64(PEM) once
        if parsed["ca_data"]:
            ca_pem = base64.b64decode(parsed["ca_data"]).decode()
        else:
            ca_pem = _extract_control_plane_ca(client, name)
        container.reload()
        return {
            "docker_id": container.id,
            "endpoint": parsed["endpoint"],
            "ca_data": base64.b64encode(ca_pem.encode()).decode(),
            "kubernetes_version": k8s_version,
        }

    deadline = time.time() + CREATE_TIMEOUT
    failed_for_good = False
    last_mem_log = 0.0
    try:
        while time.time() < deadline:
            parsed = _read_kubeconfig()
            if parsed:
                return _result(parsed)
            container.reload()
            if container.status in ("exited", "dead"):
                # the kubeconfig may have landed in the same window as the exit —
                # eks-a writes it right before finishing — so re-read once more
                parsed = _read_kubeconfig()
                if parsed:
                    return _result(parsed)
                tail = _log_tail(container)
                # eksctl failed definitively: don't leak the helper and any
                # partially created children (a timeout, in contrast, is
                # ambiguous — the cluster may be healthy on a slow machine)
                failed_for_good = True
                raise RuntimeError(f"eksctl-anywhere exited early: {tail}")
            # host memory watch: an OOM mid-create kills nodes silently and is
            # the worst failure mode to debug afterwards
            avail = available_mem_bytes()
            if avail is not None and time.time() - last_mem_log >= 60:
                last_mem_log = time.time()
                if avail < MIN_FREE_MEM_BYTES:
                    logger.warning(
                        "EKS Anywhere: provisioning %s with LOW memory — %.1f GiB available (floor %.1f GiB)",
                        name, avail / 1024**3, MIN_FREE_MEM_BYTES / 1024**3,
                    )
                else:
                    logger.info(
                        "EKS Anywhere: provisioning %s — %.1f GiB RAM available",
                        name, avail / 1024**3,
                    )
            time.sleep(5)
        tail = _log_tail(container)
        raise RuntimeError(f"eksctl-anywhere timed out after {CREATE_TIMEOUT}s: {tail}")
    finally:
        if failed_for_good:
            _sweep_containers(client, name)


def apply_identity_providers(client, *, name: str, region: str, idp_records: list[dict]) -> None:
    """Rewrite the cluster spec with the current IdP set and `upgrade` it in.

    EKS-A configures apiserver OIDC via OIDCConfig documents + identityProviderRefs
    in the cluster spec; changes apply through `eksctl anywhere upgrade cluster`.
    Blocks until the upgrade finishes; raises RuntimeError on failure so the
    caller can log and leave the IdP records as-is.
    """
    base_dir = workdir(name, region)
    spec_path = os.path.join(base_dir, f"{name}.yaml")
    with open(spec_path) as f:
        current = list(yaml.safe_load_all(f))
    k8s_version = (current[0].get("spec") or {}).get("kubernetesVersion") or map_kubernetes_version("")
    with open(spec_path, "w") as f:
        f.write(cluster_config_yaml(name, k8s_version, identity_providers=idp_records))

    binary = resolve_binary()
    container = client.containers.run(
        image=RUNNER_IMAGE,
        command=["sh", "-c", _runner_script(binary, "upgrade", name)],
        detach=True,
        name=f"ministack-eks-anywhere-up-{region}-{name}",
        working_dir=base_dir,
        environment={
            "EKA_BIN_URL": binary["url"],
            "EKA_BIN_SHA256": binary["sha256"],
            "EKA_EKSCTL_URL": EKSCTL_BINARY_URL,
            "DOCKER_HOST": "unix:///var/run/docker.sock",
        },
        volumes={
            "/var/run/docker.sock": {"bind": "/var/run/docker.sock"},
            base_dir: {"bind": base_dir},
        },
        labels=container_reaper.own_labels(
            "eks", cluster_name=name, region=region, backend="eks-anywhere"
        ),
    )
    deadline = time.time() + UPGRADE_TIMEOUT
    try:
        while time.time() < deadline:
            container.reload()
            if container.status in ("exited", "dead"):
                exit_code = (container.attrs.get("State") or {}).get("ExitCode", 1)
                tail = _log_tail(container)
                if exit_code == 0:
                    logger.info("EKS Anywhere: OIDC config applied to %s", name)
                    return
                raise RuntimeError(f"eksctl-anywhere upgrade failed (exit {exit_code}): {tail}")
            time.sleep(5)
        raise RuntimeError(f"eksctl-anywhere upgrade timed out after {UPGRADE_TIMEOUT}s: {_log_tail(container)}")
    finally:
        # the exited helper keeps the fixed name alive — leaving it makes the
        # next apply fail with a 409 name conflict (observed live)
        try:
            container.remove(v=True, force=True)
        except Exception:
            pass

def _extract_control_plane_ca(client, cluster_name: str) -> str:
    """PEM of the cluster CA, read from a kubeadm control-plane child container.

    CAPD control planes are kubeadm nodes carrying /etc/kubernetes/pki/ca.crt;
    DescribeCluster needs that cert even though the generated kubeconfig skips
    it in favor of insecure-skip-tls-verify. Returns "" when nothing matches.
    """
    import base64

    try:
        for c in client.containers.list():
            if not c.name.startswith(f"{cluster_name}-"):
                continue
            try:
                out = c.exec_run(["cat", "/etc/kubernetes/pki/ca.crt"])
                pem = (
                    out.output.decode("utf-8", errors="replace").strip()
                    if out.output else ""
                )
                if pem.startswith("-----BEGIN CERTIFICATE-----"):
                    logger.info("EKS Anywhere: extracted cluster CA from %s", c.name)
                    # keep canonical PEM line breaks — clients decode b64 and
                    # expect the standard BEGIN/END block layout
                    return pem
            except Exception:
                continue
    except Exception:
        pass
    return ""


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
            binary = resolve_binary()
            runner = client.containers.run(
                image=RUNNER_IMAGE,
                detach=True,
                name=f"ministack-eks-anywhere-del-{name}",
                working_dir=spec_dir,
                environment={
                    "EKA_BIN_URL": binary["url"],
                    "EKA_BIN_SHA256": binary["sha256"],
                    "EKA_EKSCTL_URL": EKSCTL_BINARY_URL,
                    "DOCKER_HOST": "unix:///var/run/docker.sock",
                },
                volumes={
                    "/var/run/docker.sock": {"bind": "/var/run/docker.sock"},
                    spec_dir: {"bind": spec_dir},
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
    _sweep_containers(client, name)
    # 3) drop the workdir: eks-a refuses CreateCluster with a same-name spec
    # on disk ("old cluster config file exists"), and MiniStack owns this state
    if spec_dir:
        import shutil

        shutil.rmtree(spec_dir, ignore_errors=True)
        # drop now-empty {region}/ and eks-anywhere/ parents left behind
        parent = os.path.dirname(spec_dir)
        root = os.path.join(STATE_DIR, "eks-anywhere")
        while os.path.isdir(parent) and not os.listdir(parent) and parent.startswith(root):
            os.rmdir(parent)
            parent = os.path.dirname(parent)


def _sweep_containers(client, name: str) -> None:
    """Force-remove the helper and any child container embedding the cluster name.

    Used by DeleteCluster and by provision() when eksctl fails definitively —
    without it each failed create leaks its runner and partial children (the
    ~10-container pileup reported on 2026-08-22).
    """
    for c in client.containers.list(all=True):
        try:
            cname = c.name
            owned = (
                cname.startswith("ministack-eks-anywhere")
                # eks-a's own long-running tool containers (eksa_<ts>) are only
                # ever created by our runner; they outlive deletes otherwise
                or cname.startswith("eksa_")
                or f"{name}-" in cname
                or cname == name
            )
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
