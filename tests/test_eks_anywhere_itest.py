"""
EKS Anywhere backend integration tests — OPT-IN.

These spawn REAL EKS Anywhere clusters through the host Docker engine:
~10 minutes per create, multi-GB image pulls, ~4 GB RAM per cluster.
They never run in normal CI; execute explicitly with:

    MINISTACK_EKSANYWHERE_ITEST=1 uv run --extra dev pytest tests/test_eks_anywhere_itest.py -v

Requires Docker socket access and the resource floor of the EKS-A Docker
provider (4 CPU / 16 GB RAM / 30 GB disk on the admin machine).
"""

import base64
import os
import time

import pytest

pytestmark = [
    pytest.mark.serial,
    pytest.mark.skipif(
        os.environ.get("MINISTACK_EKSANYWHERE_ITEST") != "1",
        reason="opt-in: spawns real EKS Anywhere clusters (~10 min, multi-GB pulls); "
        "set MINISTACK_EKSANYWHERE_ITEST=1 to run",
    ),
]


def _reload_backends():
    """Reload both modules so module-level env constants re-read with the
    eksanywhere backend selected."""
    import importlib

    os.environ["EKS_BACKEND"] = "eksanywhere"
    from ministack.services import eks as eks_mod
    from ministack.services import eks_anywhere as eksa

    importlib.reload(eksa)
    importlib.reload(eks_mod)
    return eks_mod, eksa


def _restore_k3s_backend(eks_mod):
    import importlib

    os.environ["EKS_BACKEND"] = "k3s"
    importlib.reload(eks_mod)


def _wait_active(eks_mod, name, timeout_s=1800):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        cluster = eks_mod._clusters.get(name)
        if cluster and cluster.get("status") == "ACTIVE":
            ca = base64.b64decode(cluster["certificateAuthority"]["data"])
            assert ca.startswith(b"-----BEGIN CERTIFICATE-----"), (
                f"expected real CA PEM, got: {ca[:40]!r}"
            )
            return cluster
        time.sleep(10)
    raise AssertionError(f"cluster {name} did not reach ACTIVE within {timeout_s}s")


def test_eksanywhere_full_lifecycle():
    """Create → ACTIVE with real CA → delete removes containers + workdir.

    This is the same cycle validated manually against eksctl-anywhere v0.26.x;
    it exercises provision(), kubeconfig parsing, control-plane CA extraction
    and both teardown paths for real.
    """
    import docker as docker_lib

    from ministack.core.persistence import STATE_DIR

    eks_mod, _eksa = _reload_backends()
    try:
        assert eks_mod._EKS_ANYWHERE_BACKEND is True
        resp = eks_mod._create_cluster(
            {"name": "it-eksa", "version": "1.36", "resourcesVpcConfig": {"subnetIds": ["subnet-1"]}}
        )
        assert resp is not None  # CREATING returned immediately

        cluster = _wait_active(eks_mod, "it-eksa")
        assert cluster["endpoint"].startswith("https://")

        kc = os.path.join(
            STATE_DIR, "eks-anywhere", "us-east-1", "it-eksa", "it-eksa",
            "it-eksa-eks-a-cluster.kubeconfig",
        )
        assert os.path.exists(kc), "kubeconfig must be world-readable after chmod"

        eks_mod._delete_cluster("it-eksa")
        client = docker_lib.from_env()
        leftovers = [c.name for c in client.containers.list(all=True) if "it-eksa-" in c.name]
        assert not leftovers, f"orphaned containers after delete: {leftovers}"
        assert not os.path.exists(os.path.dirname(kc)), "workdir must be removed on delete"
    finally:
        _restore_k3s_backend(eks_mod)
