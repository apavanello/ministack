"""
Integration tests for EKS service emulator.
Tests cluster CRUD, nodegroup CRUD, tags, and CloudFormation provisioning.
k3s Docker container tests require Docker socket access.
"""
import asyncio
import json
import os
import time
import uuid
from urllib.parse import quote

import boto3
import pytest
from botocore.exceptions import ClientError

ENDPOINT = os.environ.get("MINISTACK_ENDPOINT", "http://localhost:4566").rstrip("/")
REGION = "us-east-1"


@pytest.fixture(scope="module")
def eks():
    return boto3.client("eks", endpoint_url=ENDPOINT,
                        aws_access_key_id="test", aws_secret_access_key="test",
                        region_name=REGION)


@pytest.fixture(scope="module")
def cfn():
    return boto3.client("cloudformation", endpoint_url=ENDPOINT,
                        aws_access_key_id="test", aws_secret_access_key="test",
                        region_name=REGION)


def _uid():
    return uuid.uuid4().hex[:8]


@pytest.fixture
def eks_mod(monkeypatch):
    from ministack.core.responses import set_request_account_id, set_request_region
    from ministack.services import eks as eks_service

    monkeypatch.setattr(eks_service, "_get_docker", lambda: None)
    set_request_account_id("000000000000")
    set_request_region(REGION)
    eks_service.reset()
    yield eks_service
    eks_service.reset()


def _eks_direct(eks_service, method, path, body=None, query=None):
    payload = json.dumps(body or {}).encode("utf-8") if body is not None else b""
    status, headers, raw_body = asyncio.run(
        eks_service.handle_request(method, path, {}, payload, query or {})
    )
    if raw_body:
        parsed_body = json.loads(raw_body.decode("utf-8"))
    else:
        parsed_body = {}
    return status, headers, parsed_body


def _eks_direct_create_cluster(eks_service, name):
    status, _headers, body = _eks_direct(
        eks_service,
        "POST",
        "/clusters",
        {
            "name": name,
            "roleArn": "arn:aws:iam::000000000000:role/eks-role",
            "resourcesVpcConfig": {},
        },
    )
    assert status == 200
    return body["cluster"]["arn"]


# ---------------------------------------------------------------------------
# Cluster CRUD
# ---------------------------------------------------------------------------

def test_eks_create_describe_delete_cluster(eks):
    """Test EKS API contract: create → describe → delete → gone."""
    name = f"test-cluster-{_uid()}"
    resp = eks.create_cluster(
        name=name,
        version="1.30",
        roleArn="arn:aws:iam::000000000000:role/eks-role",
        resourcesVpcConfig={"subnetIds": ["subnet-1", "subnet-2"]},
    )
    cluster = resp["cluster"]
    assert cluster["name"] == name
    assert cluster["status"] in ("CREATING", "ACTIVE")
    assert cluster["version"] == "1.30"
    assert "arn" in cluster
    assert f"cluster/{name}" in cluster["arn"]
    assert "endpoint" in cluster
    assert "certificateAuthority" in cluster
    assert "identity" in cluster
    assert "oidc" in cluster["identity"]

    # Describe — wait for background thread to finish.
    # In CI the first describe can transiently fail; retry with backoff.
    resp = None
    for attempt in range(60):
        try:
            resp = eks.describe_cluster(name=name)
            if resp["cluster"]["status"] == "ACTIVE":
                break
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
        time.sleep(0.5)
    assert resp is not None, f"Cluster {name} never became describable after 30s"
    assert resp["cluster"]["name"] == name
    assert resp["cluster"]["status"] in ("ACTIVE", "CREATING")

    # Delete
    resp = eks.delete_cluster(name=name)
    assert resp["cluster"]["name"] == name

    # Verify gone
    with pytest.raises(ClientError) as exc:
        eks.describe_cluster(name=name)
    assert exc.value.response["Error"]["Code"] == "ResourceNotFoundException"


def test_eks_create_duplicate_cluster(eks):
    name = f"dup-cluster-{_uid()}"
    eks.create_cluster(name=name, roleArn="arn:aws:iam::000000000000:role/r",
                       resourcesVpcConfig={})
    with pytest.raises(ClientError) as exc:
        eks.create_cluster(name=name, roleArn="arn:aws:iam::000000000000:role/r",
                           resourcesVpcConfig={})
    assert exc.value.response["Error"]["Code"] == "ResourceInUseException"
    eks.delete_cluster(name=name)


def test_eks_list_clusters(eks):
    name = f"list-cluster-{_uid()}"
    eks.create_cluster(name=name, roleArn="arn:aws:iam::000000000000:role/r",
                       resourcesVpcConfig={})
    resp = eks.list_clusters()
    assert name in resp["clusters"]
    eks.delete_cluster(name=name)


def test_eks_resources_are_region_scoped_direct(eks_mod):
    """Same-name clusters and children remain independent across regions."""
    from ministack.core.responses import set_request_region

    cluster_name = f"regional-{_uid()}"
    nodegroup_name = "workers"
    addon_name = "vpc-cni"
    idp_name = "regional-idp"
    principal_arn = "arn:aws:iam::000000000000:role/regional-access"
    policy_arn = (
        "arn:aws:eks::aws:cluster-access-policy/AmazonEKSViewPolicy"
    )
    regions = {
        "us-east-1": "east",
        "us-west-2": "west",
    }
    cluster_arns = {}

    for region, marker in regions.items():
        set_request_region(region)
        cluster_arn = _eks_direct_create_cluster(eks_mod, cluster_name)
        cluster_arns[region] = cluster_arn
        assert f":{region}:" in cluster_arn

        status, _headers, _body = _eks_direct(
            eks_mod,
            "POST",
            f"/clusters/{cluster_name}/node-groups",
            {
                "nodegroupName": nodegroup_name,
                "nodeRole": "arn:aws:iam::000000000000:role/node-role",
                "subnets": ["subnet-1"],
            },
        )
        assert status == 200

        status, _headers, _body = _eks_direct(
            eks_mod,
            "POST",
            f"/clusters/{cluster_name}/addons",
            {"addonName": addon_name},
        )
        assert status == 200

        status, _headers, _body = _eks_direct(
            eks_mod,
            "POST",
            f"/clusters/{cluster_name}/access-entries",
            {"principalArn": principal_arn},
        )
        assert status == 200

        encoded_principal = quote(principal_arn, safe="")
        status, _headers, _body = _eks_direct(
            eks_mod,
            "POST",
            (
                f"/clusters/{cluster_name}/access-entries/"
                f"{encoded_principal}/access-policies"
            ),
            {
                "policyArn": policy_arn,
                "accessScope": {"type": "cluster", "namespaces": []},
            },
        )
        assert status == 200

        status, _headers, _body = _eks_direct(
            eks_mod,
            "POST",
            f"/clusters/{cluster_name}/identity-provider-configs/associate",
            {
                "oidc": {
                    "identityProviderConfigName": idp_name,
                    "issuerUrl": f"https://{marker}.example/issuer",
                    "clientId": f"{marker}-client",
                },
            },
        )
        assert status == 200

        status, _headers, _body = _eks_direct(
            eks_mod,
            "POST",
            f"/tags/{quote(cluster_arn, safe='')}",
            {"tags": {"region": marker}},
        )
        assert status == 200

    for region, marker in regions.items():
        set_request_region(region)
        status, _headers, body = _eks_direct(
            eks_mod, "GET", f"/clusters/{cluster_name}"
        )
        assert status == 200
        assert body["cluster"]["arn"] == cluster_arns[region]

        status, _headers, body = _eks_direct(
            eks_mod, "GET", f"/clusters/{cluster_name}/node-groups"
        )
        assert status == 200
        assert body["nodegroups"] == [nodegroup_name]

        status, _headers, body = _eks_direct(
            eks_mod, "GET", f"/clusters/{cluster_name}/addons"
        )
        assert status == 200
        assert body["addons"] == [addon_name]

        status, _headers, body = _eks_direct(
            eks_mod, "GET", f"/clusters/{cluster_name}/access-entries"
        )
        assert status == 200
        assert body["accessEntries"] == [principal_arn]

        status, _headers, body = _eks_direct(
            eks_mod,
            "GET",
            (
                f"/clusters/{cluster_name}/access-entries/"
                f"{quote(principal_arn, safe='')}/access-policies"
            ),
        )
        assert status == 200
        assert [policy["policyArn"] for policy in body["associatedAccessPolicies"]] == [
            policy_arn
        ]

        status, _headers, body = _eks_direct(
            eks_mod,
            "POST",
            f"/clusters/{cluster_name}/identity-provider-configs/describe",
            {"identityProviderConfig": {"type": "oidc", "name": idp_name}},
        )
        assert status == 200
        oidc = body["identityProviderConfig"]["oidc"]
        assert oidc["clientId"] == f"{marker}-client"

        status, _headers, body = _eks_direct(
            eks_mod,
            "GET",
            f"/tags/{quote(cluster_arns[region], safe='')}",
        )
        assert status == 200
        assert body["tags"] == {"region": marker}

    set_request_region("us-east-1")
    status, _headers, _body = _eks_direct(
        eks_mod, "DELETE", f"/clusters/{cluster_name}"
    )
    assert status == 200

    set_request_region("us-west-2")
    status, _headers, body = _eks_direct(
        eks_mod, "GET", f"/clusters/{cluster_name}"
    )
    assert status == 200
    assert body["cluster"]["arn"] == cluster_arns["us-west-2"]
    status, _headers, body = _eks_direct(
        eks_mod, "GET", f"/clusters/{cluster_name}/node-groups"
    )
    assert status == 200
    assert body["nodegroups"] == [nodegroup_name]


def test_eks_delete_nonexistent_cluster(eks):
    with pytest.raises(ClientError) as exc:
        eks.delete_cluster(name="nonexistent-cluster-xyz")
    assert exc.value.response["Error"]["Code"] == "ResourceNotFoundException"


# ---------------------------------------------------------------------------
# Nodegroup CRUD
# ---------------------------------------------------------------------------

def test_eks_create_describe_delete_nodegroup(eks):
    cluster = f"ng-cluster-{_uid()}"
    eks.create_cluster(name=cluster, roleArn="arn:aws:iam::000000000000:role/r",
                       resourcesVpcConfig={})
    ng_name = f"ng-{_uid()}"
    resp = eks.create_nodegroup(
        clusterName=cluster,
        nodegroupName=ng_name,
        scalingConfig={"minSize": 1, "maxSize": 3, "desiredSize": 2},
        instanceTypes=["t3.large"],
        nodeRole="arn:aws:iam::000000000000:role/node-role",
        subnets=["subnet-1"],
        diskSize=50,
    )
    ng = resp["nodegroup"]
    assert ng["nodegroupName"] == ng_name
    assert ng["clusterName"] == cluster
    assert ng["status"] == "ACTIVE"
    assert ng["scalingConfig"]["desiredSize"] == 2
    assert ng["instanceTypes"] == ["t3.large"]
    assert ng["diskSize"] == 50
    assert "nodegroupArn" in ng

    # Describe
    resp = eks.describe_nodegroup(clusterName=cluster, nodegroupName=ng_name)
    assert resp["nodegroup"]["nodegroupName"] == ng_name

    # List
    resp = eks.list_nodegroups(clusterName=cluster)
    assert ng_name in resp["nodegroups"]

    # Delete
    resp = eks.delete_nodegroup(clusterName=cluster, nodegroupName=ng_name)
    assert resp["nodegroup"]["status"] == "DELETING"

    # Verify gone
    with pytest.raises(ClientError) as exc:
        eks.describe_nodegroup(clusterName=cluster, nodegroupName=ng_name)
    assert exc.value.response["Error"]["Code"] == "ResourceNotFoundException"

    eks.delete_cluster(name=cluster)


def test_eks_nodegroup_nonexistent_cluster(eks):
    with pytest.raises(ClientError) as exc:
        eks.create_nodegroup(clusterName="no-such-cluster", nodegroupName="ng1",
                             nodeRole="arn:aws:iam::000000000000:role/r",
                             subnets=["subnet-1"])
    assert exc.value.response["Error"]["Code"] == "ResourceNotFoundException"


def test_eks_delete_cluster_cascades_nodegroups(eks):
    cluster = f"cascade-{_uid()}"
    eks.create_cluster(name=cluster, roleArn="arn:aws:iam::000000000000:role/r",
                       resourcesVpcConfig={})
    for i in range(3):
        eks.create_nodegroup(clusterName=cluster, nodegroupName=f"ng-{i}",
                             nodeRole="arn:aws:iam::000000000000:role/r",
                             subnets=["subnet-1"])
    resp = eks.list_nodegroups(clusterName=cluster)
    assert len(resp["nodegroups"]) == 3

    eks.delete_cluster(name=cluster)

    with pytest.raises(ClientError):
        eks.list_nodegroups(clusterName=cluster)


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------

def test_eks_tag_cluster(eks):
    name = f"tag-cluster-{_uid()}"
    eks.create_cluster(name=name, roleArn="arn:aws:iam::000000000000:role/r",
                       resourcesVpcConfig={}, tags={"env": "test"})
    arn = eks.describe_cluster(name=name)["cluster"]["arn"]

    resp = eks.list_tags_for_resource(resourceArn=arn)
    assert resp["tags"]["env"] == "test"

    eks.tag_resource(resourceArn=arn, tags={"team": "platform"})
    resp = eks.list_tags_for_resource(resourceArn=arn)
    assert resp["tags"]["team"] == "platform"
    assert resp["tags"]["env"] == "test"

    eks.untag_resource(resourceArn=arn, tagKeys=["env"])
    resp = eks.list_tags_for_resource(resourceArn=arn)
    assert "env" not in resp["tags"]
    assert resp["tags"]["team"] == "platform"

    eks.delete_cluster(name=name)


def test_eks_tag_resource_accepts_supported_local_arn_shapes_direct(eks_mod):
    cluster = f"tag-shapes-{_uid()}"
    cluster_arn = _eks_direct_create_cluster(eks_mod, cluster)

    status, _headers, body = _eks_direct(
        eks_mod,
        "POST",
        f"/clusters/{cluster}/node-groups",
        {
            "nodegroupName": "workers",
            "nodeRole": "arn:aws:iam::000000000000:role/node-role",
            "subnets": ["subnet-1"],
        },
    )
    assert status == 200
    nodegroup_arn = body["nodegroup"]["nodegroupArn"]

    status, _headers, body = _eks_direct(
        eks_mod,
        "POST",
        f"/clusters/{cluster}/addons",
        {"addonName": "vpc-cni"},
    )
    assert status == 200
    addon_arn = body["addon"]["addonArn"]

    principal = "arn:aws:iam::000000000000:role/eks-access"
    status, _headers, body = _eks_direct(
        eks_mod,
        "POST",
        f"/clusters/{cluster}/access-entries",
        {"principalArn": principal},
    )
    assert status == 200
    access_entry_arn = body["accessEntry"]["accessEntryArn"]

    status, _headers, _body = _eks_direct(
        eks_mod,
        "POST",
        f"/clusters/{cluster}/identity-provider-configs/associate",
        {
            "oidc": {
                "identityProviderConfigName": "tag-idp",
                "issuerUrl": "https://example/issuer",
                "clientId": "client-1",
            },
        },
    )
    assert status == 200
    status, _headers, body = _eks_direct(
        eks_mod,
        "POST",
        f"/clusters/{cluster}/identity-provider-configs/describe",
        {"identityProviderConfig": {"type": "oidc", "name": "tag-idp"}},
    )
    assert status == 200
    idp_arn = body["identityProviderConfig"]["oidc"]["identityProviderConfigArn"]

    for arn in (cluster_arn, nodegroup_arn, addon_arn, access_entry_arn, idp_arn):
        path_arn = quote(arn, safe="") if arn == cluster_arn else arn
        status, _headers, body = _eks_direct(
            eks_mod,
            "POST",
            f"/tags/{path_arn}",
            {"tags": {"scope": "local"}},
        )
        assert status == 200
        assert body == {}

        status, _headers, body = _eks_direct(eks_mod, "GET", f"/tags/{path_arn}")
        assert status == 200
        assert body["tags"]["scope"] == "local"
        assert eks_mod._tags.get(arn) == {"scope": "local"}


def test_eks_tag_apis_reject_invalid_resource_arns_before_tags_direct(eks_mod):
    cluster = f"tag-invalid-{_uid()}"
    cluster_arn = _eks_direct_create_cluster(eks_mod, cluster)
    _eks_direct(eks_mod, "POST", f"/tags/{cluster_arn}", {"tags": {"existing": "tag"}})
    existing_tags = dict(eks_mod._tags.items())

    invalid_arns = [
        "not-an-arn",
        cluster_arn.replace("arn:aws:", "arn:aws-cn:"),
        cluster_arn.replace(":eks:", ":sqs:"),
        cluster_arn.replace(":000000000000:", ":111111111111:"),
        cluster_arn.replace(f":{REGION}:", ":us-west-2:"),
        f"{cluster_arn}/extra",
        f"arn:aws:eks:{REGION}:000000000000:fargateprofile/{cluster}/fp/abc123",
    ]

    for arn in invalid_arns:
        for method, request_body, query in (
            ("GET", None, None),
            ("POST", {"tags": {"bad": "tag"}}, None),
            ("DELETE", None, {"tagKeys": "existing"}),
        ):
            status, _headers, body = _eks_direct(
                eks_mod,
                method,
                f"/tags/{arn}",
                request_body,
                query,
            )
            assert status == 400
            assert body["__type"] == "InvalidParameterException"
            assert dict(eks_mod._tags.items()) == existing_tags


def test_eks_tag_apis_reject_missing_local_resources_before_tags_direct(eks_mod):
    cluster = f"tag-missing-{_uid()}"
    cluster_arn = _eks_direct_create_cluster(eks_mod, cluster)
    _eks_direct(eks_mod, "POST", f"/tags/{cluster_arn}", {"tags": {"existing": "tag"}})
    existing_tags = dict(eks_mod._tags.items())
    missing_arn = f"arn:aws:eks:{REGION}:000000000000:cluster/no-such-cluster"

    for method, request_body, query in (
        ("GET", None, None),
        ("POST", {"tags": {"bad": "tag"}}, None),
        ("DELETE", None, {"tagKeys": "existing"}),
    ):
        status, _headers, body = _eks_direct(
            eks_mod,
            method,
            f"/tags/{missing_arn}",
            request_body,
            query,
        )
        assert status == 404
        assert body["__type"] == "ResourceNotFoundException"
        assert dict(eks_mod._tags.items()) == existing_tags


# ---------------------------------------------------------------------------
# CloudFormation
# ---------------------------------------------------------------------------

def test_eks_cfn_cluster(cfn, eks):
    uid = _uid()
    cluster_name = f"cfn-eks-{uid}"
    template = json.dumps({
        "AWSTemplateFormatVersion": "2010-09-09",
        "Resources": {
            "Cluster": {
                "Type": "AWS::EKS::Cluster",
                "Properties": {
                    "Name": cluster_name,
                    "Version": "1.30",
                    "RoleArn": "arn:aws:iam::000000000000:role/eks-role",
                    "ResourcesVpcConfig": {
                        "subnetIds": ["subnet-1", "subnet-2"],
                    },
                },
            },
        },
    })
    stack_name = f"eks-stack-{uid}"
    cfn.create_stack(StackName=stack_name, TemplateBody=template)

    # Poll for stack — deploy runs as an async task
    stack = None
    for _ in range(30):
        try:
            stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
            if stack["StackStatus"] not in ("CREATE_IN_PROGRESS",):
                break
        except Exception:
            pass
        time.sleep(1)
    assert stack is not None, f"Stack {stack_name} never appeared"
    assert stack["StackStatus"] == "CREATE_COMPLETE"

    resp = eks.describe_cluster(name=cluster_name)
    assert resp["cluster"]["name"] == cluster_name

    cfn.delete_stack(StackName=stack_name)
    time.sleep(2)


# -- k3s container run kwargs ----------------------------------------------
#
# Issue #611: k3s requires `--privileged` to remount /sys/fs/cgroup; without
# it the container exits on boot with "failed to evacuate root cgroup". The
# kwargs builder is unit-tested in isolation so this doesn't depend on Docker
# being available in CI.


def test_eks_k3s_run_kwargs_includes_privileged():
    """Regression for #611: k3s server mode needs privileged=True."""
    from ministack.services.eks import _k3s_run_kwargs

    kwargs = _k3s_run_kwargs(name="test-cluster", region=REGION, port=16443)

    assert kwargs["privileged"] is True, (
        "k3s requires privileged=True — without it the cgroup remount fails "
        "with 'failed to evacuate root cgroup' (issue #611)"
    )


def test_eks_k3s_run_kwargs_port_mapping():
    """The 6443 port mapping must be present (the issue report flagged this
    as missing — it wasn't, but lock it in so it stays present)."""
    from ministack.services.eks import _k3s_run_kwargs

    kwargs = _k3s_run_kwargs(name="test-cluster", region=REGION, port=16443)
    assert kwargs["ports"] == {"6443/tcp": 16443}


def test_eks_k3s_run_kwargs_network_optional():
    """`network` is set only when ms_network is provided."""
    from ministack.services.eks import _k3s_run_kwargs

    no_net = _k3s_run_kwargs(name="c1", region=REGION, port=16443)
    assert "network" not in no_net

    with_net = _k3s_run_kwargs(
        name="c1", region=REGION, port=16443, ms_network="ministack-net"
    )
    assert with_net["network"] == "ministack-net"


def test_eks_k3s_run_kwargs_container_name_and_labels_are_region_scoped():
    """Same-name clusters in different regions need distinct containers."""
    from ministack.services.eks import _k3s_run_kwargs

    east = _k3s_run_kwargs(name="my-cluster", region="us-east-1", port=16443)
    west = _k3s_run_kwargs(name="my-cluster", region="us-west-2", port=16444)

    assert east["name"] == "ministack-eks-us-east-1-my-cluster"
    assert west["name"] == "ministack-eks-us-west-2-my-cluster"
    # Subset, not equality: containers also carry the ownership labels
    # (`ministack.instance` / `ministack.boot`) that scope reaping to this
    # MiniStack. This test is about region scoping, so it asserts only that.
    assert {
        "ministack": "eks",
        "cluster_name": "my-cluster",
        "region": "us-east-1",
    }.items() <= east["labels"].items()
    assert west["labels"]["region"] == "us-west-2"


def test_eks_k3s_run_kwargs_host_gateway_extra_host():
    """The k3s node must be able to reach a host-run MiniStack for ECR
    registry mirroring (#1054) — host.docker.internal via host-gateway."""
    from ministack.services.eks import _k3s_run_kwargs

    kwargs = _k3s_run_kwargs(name="c1", region=REGION, port=16443)
    assert kwargs["extra_hosts"] == {"host.docker.internal": "host-gateway"}


def test_eks_ecr_registry_hosts_from_cluster_arn():
    """ECR mirror hostnames derive from the cluster ARN, not contextvars,
    so restore/restart paths (no request context) behave like create (#1054)."""
    from ministack.services.eks import _ecr_registry_hosts

    cluster = {"arn": "arn:aws:eks:eu-west-1:123456789012:cluster/my-cluster"}
    assert _ecr_registry_hosts(cluster) == ["123456789012.dkr.ecr.eu-west-1.amazonaws.com"]
    assert _ecr_registry_hosts({"arn": "not-an-arn"}) == []
    assert _ecr_registry_hosts({}) == []


def test_eks_k3s_registries_yaml_shape(monkeypatch):
    """registries.yaml maps the cluster's ECR hostname to the gateway; with
    no shared network the endpoint goes through host.docker.internal (#1054)."""
    from ministack.services.eks import _k3s_registries_yaml

    monkeypatch.delenv("GATEWAY_PORT", raising=False)
    monkeypatch.delenv("EDGE_PORT", raising=False)
    yaml_bytes = _k3s_registries_yaml(
        None, None, ["123456789012.dkr.ecr.eu-west-1.amazonaws.com"])
    text = yaml_bytes.decode()
    assert text == (
        "mirrors:\n"
        '  "123456789012.dkr.ecr.eu-west-1.amazonaws.com":\n'
        "    endpoint:\n"
        '      - "http://host.docker.internal:4566"\n'
    )
    assert _k3s_registries_yaml(None, None, []) is None


def test_eks_addon_lifecycle(eks):
    """CreateAddon / DescribeAddon / ListAddons / UpdateAddon / DeleteAddon.
    Issue #752: terraform aws_eks_addon fails on missing POST /clusters/{name}/addons."""
    import uuid as _uuid
    cn = f"addons-{_uuid.uuid4().hex[:8]}"
    eks.create_cluster(
        name=cn, roleArn="arn:aws:iam::000000000000:role/eks",
        resourcesVpcConfig={"subnetIds": ["subnet-1", "subnet-2"]},
    )
    try:
        # Create the 4 standard addons in one go.
        for name in ("vpc-cni", "coredns", "kube-proxy", "aws-ebs-csi-driver"):
            r = eks.create_addon(clusterName=cn, addonName=name)
            assert r["addon"]["addonName"] == name
            assert r["addon"]["status"] == "ACTIVE"
            assert f":addon/{cn}/{name}/" in r["addon"]["addonArn"]

        # Describe one.
        r = eks.describe_addon(clusterName=cn, addonName="coredns")
        assert r["addon"]["status"] == "ACTIVE"
        assert r["addon"]["addonName"] == "coredns"

        # List all.
        lst = eks.list_addons(clusterName=cn)["addons"]
        assert set(lst) == {"vpc-cni", "coredns", "kube-proxy", "aws-ebs-csi-driver"}

        # Update changes the version and surfaces a successful update record.
        upd = eks.update_addon(
            clusterName=cn, addonName="coredns",
            addonVersion="v1.11.4-eksbuild.1",
        )
        assert upd["update"]["status"] == "Successful"
        r = eks.describe_addon(clusterName=cn, addonName="coredns")
        assert r["addon"]["addonVersion"] == "v1.11.4-eksbuild.1"

        # Delete returns DELETING and the addon is gone afterwards.
        d = eks.delete_addon(clusterName=cn, addonName="vpc-cni")
        assert d["addon"]["status"] == "DELETING"
        with pytest.raises(ClientError) as e:
            eks.describe_addon(clusterName=cn, addonName="vpc-cni")
        assert e.value.response["Error"]["Code"] == "ResourceNotFoundException"
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_eks_addon_create_on_missing_cluster_404(eks):
    import uuid as _uuid
    missing = f"no-such-cluster-{_uuid.uuid4().hex[:6]}"
    with pytest.raises(ClientError) as e:
        eks.create_addon(clusterName=missing, addonName="vpc-cni")
    assert e.value.response["Error"]["Code"] == "ResourceNotFoundException"


def test_eks_addon_create_duplicate_returns_resource_in_use(eks):
    import uuid as _uuid
    cn = f"addons-dup-{_uuid.uuid4().hex[:8]}"
    eks.create_cluster(
        name=cn, roleArn="arn:aws:iam::000000000000:role/eks",
        resourcesVpcConfig={"subnetIds": ["subnet-1"]},
    )
    try:
        eks.create_addon(clusterName=cn, addonName="vpc-cni")
        with pytest.raises(ClientError) as e:
            eks.create_addon(clusterName=cn, addonName="vpc-cni")
        assert e.value.response["Error"]["Code"] == "ResourceInUseException"
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# AssociateEncryptionConfig
# ---------------------------------------------------------------------------

def test_eks_associate_encryption_config(eks):
    cn = f"enc-{_uid()}"
    key_arn = f"arn:aws:kms:{REGION}:000000000000:key/{uuid.uuid4()}"
    eks.create_cluster(
        name=cn, roleArn="arn:aws:iam::000000000000:role/eks",
        resourcesVpcConfig={"subnetIds": ["subnet-1"]},
    )
    try:
        resp = eks.associate_encryption_config(
            clusterName=cn,
            encryptionConfig=[{"resources": ["secrets"], "provider": {"keyArn": key_arn}}],
        )
        upd = resp["update"]
        assert upd["type"] == "AssociateEncryptionConfig"
        assert upd["status"] == "Successful"
        assert upd["id"]
        desc = eks.describe_cluster(name=cn)["cluster"]
        assert desc["encryptionConfig"][0]["provider"]["keyArn"] == key_arn
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_eks_associate_encryption_config_missing_cluster(eks):
    with pytest.raises(ClientError) as e:
        eks.associate_encryption_config(
            clusterName=f"nope-{_uid()}",
            encryptionConfig=[{"resources": ["secrets"],
                               "provider": {"keyArn": "arn:aws:kms:us-east-1:000000000000:key/x"}}],
        )
    assert e.value.response["Error"]["Code"] == "ResourceNotFoundException"


def test_eks_associate_encryption_config_already_set(eks):
    cn = f"enc-dup-{_uid()}"
    cfg = [{"resources": ["secrets"],
            "provider": {"keyArn": f"arn:aws:kms:{REGION}:000000000000:key/{uuid.uuid4()}"}}]
    eks.create_cluster(
        name=cn, roleArn="arn:aws:iam::000000000000:role/eks",
        resourcesVpcConfig={"subnetIds": ["subnet-1"]},
        encryptionConfig=cfg,
    )
    try:
        with pytest.raises(ClientError) as e:
            eks.associate_encryption_config(clusterName=cn, encryptionConfig=cfg)
        assert e.value.response["Error"]["Code"] == "InvalidRequestException"
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# OIDC discovery / JWKS (IRSA)
# ---------------------------------------------------------------------------

def test_eks_oidc_issuer_is_ministack_hosted(eks):
    cn = f"oidc-{_uid()}"
    eks.create_cluster(
        name=cn, roleArn="arn:aws:iam::000000000000:role/eks",
        resourcesVpcConfig={"subnetIds": ["subnet-1"]},
    )
    try:
        issuer = eks.describe_cluster(name=cn)["cluster"]["identity"]["oidc"]["issuer"]
        # Must be reachable from clients — points at ministack, not real AWS.
        assert issuer.startswith("http://"), issuer
        assert "/oidc/id/" in issuer, issuer
        assert "amazonaws.com" not in issuer, issuer
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_eks_oidc_discovery_document(eks):
    import urllib.request
    cn = f"oidc-disc-{_uid()}"
    eks.create_cluster(
        name=cn, roleArn="arn:aws:iam::000000000000:role/eks",
        resourcesVpcConfig={"subnetIds": ["subnet-1"]},
    )
    try:
        issuer = eks.describe_cluster(name=cn)["cluster"]["identity"]["oidc"]["issuer"]
        with urllib.request.urlopen(f"{issuer}/.well-known/openid-configuration") as r:
            doc = json.loads(r.read())
        assert doc["issuer"] == issuer
        assert doc["jwks_uri"] == f"{issuer}/keys"
        assert "RS256" in doc["id_token_signing_alg_values_supported"]
        # JWKS must also be reachable and contain at least one RSA signing key.
        with urllib.request.urlopen(doc["jwks_uri"]) as r:
            jwks = json.loads(r.read())
        assert jwks["keys"]
        assert jwks["keys"][0]["kty"] == "RSA"
        assert jwks["keys"][0]["use"] == "sig"
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_eks_oidc_issuer_scheme_https_when_tls(monkeypatch):
    """With USE_SSL=1 the gateway serves TLS, so the advertised OIDC issuer and
    the discovery document both report https (terraform's
    aws_iam_openid_connect_provider rejects non-https urls). Called in-process."""
    from ministack.services import eks as eks_svc

    monkeypatch.setenv("USE_SSL", "1")
    oidc_id = eks_svc._new_oidc_id()
    issuer = eks_svc._issuer_url(oidc_id)
    assert issuer.startswith("https://"), issuer
    assert "/oidc/id/" in issuer, issuer

    status, _headers, body = eks_svc._oidc_discovery(oidc_id)
    assert status == 200
    doc = json.loads(body)
    assert doc["issuer"] == issuer
    assert doc["jwks_uri"] == f"{issuer}/keys"


def test_eks_oidc_issuer_scheme_http_without_tls(monkeypatch):
    """Default (no TLS) keeps http, matching what the plain-http gateway serves."""
    from ministack.services import eks as eks_svc

    monkeypatch.delenv("USE_SSL", raising=False)
    assert eks_svc._ministack_issuer_base().startswith("http://")


# ---------------------------------------------------------------------------
# Access Entries — modern EKS IAM bindings (replace aws-auth ConfigMap).
# Crossplane / Terraform `aws_eks_access_entry` + `aws_eks_access_policy_association`
# both flow through these APIs.
# ---------------------------------------------------------------------------


def _create_basic_cluster(eks):
    cn = f"ae-{_uid()}"
    eks.create_cluster(
        name=cn, roleArn="arn:aws:iam::000000000000:role/eks",
        resourcesVpcConfig={"subnetIds": ["subnet-1"]},
    )
    return cn


def test_eks_access_entry_create_describe_delete(eks):
    cn = _create_basic_cluster(eks)
    principal = f"arn:aws:iam::000000000000:user/test-{_uid()}"
    try:
        resp = eks.create_access_entry(
            clusterName=cn, principalArn=principal,
            kubernetesGroups=["admins"], username="admin",
            type="STANDARD",
        )
        ae = resp["accessEntry"]
        assert ae["clusterName"] == cn
        assert ae["principalArn"] == principal
        assert ae["kubernetesGroups"] == ["admins"]
        assert ae["username"] == "admin"
        assert ae["type"] == "STANDARD"
        assert ae["accessEntryArn"].startswith(
            f"arn:aws:eks:{REGION}:")

        desc = eks.describe_access_entry(
            clusterName=cn, principalArn=principal)["accessEntry"]
        assert desc["principalArn"] == principal

        # Delete returns empty body.
        eks.delete_access_entry(clusterName=cn, principalArn=principal)
        with pytest.raises(ClientError) as e:
            eks.describe_access_entry(
                clusterName=cn, principalArn=principal)
        assert e.value.response["Error"]["Code"] == "ResourceNotFoundException"
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_eks_access_entry_create_duplicate_rejected(eks):
    cn = _create_basic_cluster(eks)
    principal = f"arn:aws:iam::000000000000:role/dup-{_uid()}"
    try:
        eks.create_access_entry(clusterName=cn, principalArn=principal)
        with pytest.raises(ClientError) as e:
            eks.create_access_entry(clusterName=cn, principalArn=principal)
        assert e.value.response["Error"]["Code"] == "ResourceInUseException"
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_eks_access_entry_create_missing_cluster(eks):
    bogus = f"no-such-{_uid()}"
    with pytest.raises(ClientError) as e:
        eks.create_access_entry(
            clusterName=bogus,
            principalArn="arn:aws:iam::000000000000:role/r")
    assert e.value.response["Error"]["Code"] == "ResourceNotFoundException"


def test_eks_access_entry_list_returns_principal_arns(eks):
    cn = _create_basic_cluster(eks)
    p1 = f"arn:aws:iam::000000000000:role/list-1-{_uid()}"
    p2 = f"arn:aws:iam::000000000000:role/list-2-{_uid()}"
    try:
        eks.create_access_entry(clusterName=cn, principalArn=p1)
        eks.create_access_entry(clusterName=cn, principalArn=p2)
        listed = eks.list_access_entries(clusterName=cn)["accessEntries"]
        assert set(listed) == {p1, p2}
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_eks_access_entry_update_patches_allowed_fields(eks):
    cn = _create_basic_cluster(eks)
    principal = f"arn:aws:iam::000000000000:role/upd-{_uid()}"
    try:
        eks.create_access_entry(
            clusterName=cn, principalArn=principal,
            kubernetesGroups=["before"], username="old",
        )
        updated = eks.update_access_entry(
            clusterName=cn, principalArn=principal,
            kubernetesGroups=["after"], username="new",
        )["accessEntry"]
        assert updated["kubernetesGroups"] == ["after"]
        assert updated["username"] == "new"
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_eks_associate_access_policy_full_cycle(eks):
    cn = _create_basic_cluster(eks)
    principal = f"arn:aws:iam::000000000000:role/policy-{_uid()}"
    policy = ("arn:aws:eks::aws:cluster-access-policy/"
              "AmazonEKSClusterAdminPolicy")
    try:
        eks.create_access_entry(clusterName=cn, principalArn=principal)

        resp = eks.associate_access_policy(
            clusterName=cn, principalArn=principal,
            policyArn=policy,
            accessScope={"type": "cluster", "namespaces": []},
        )
        ap = resp["associatedAccessPolicy"]
        assert ap["policyArn"] == policy
        assert ap["accessScope"]["type"] == "cluster"

        listed = eks.list_associated_access_policies(
            clusterName=cn, principalArn=principal,
        )["associatedAccessPolicies"]
        assert len(listed) == 1
        assert listed[0]["policyArn"] == policy

        eks.disassociate_access_policy(
            clusterName=cn, principalArn=principal, policyArn=policy)
        listed_after = eks.list_associated_access_policies(
            clusterName=cn, principalArn=principal,
        )["associatedAccessPolicies"]
        assert listed_after == []
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_eks_associate_access_policy_namespace_scope_requires_namespaces(eks):
    cn = _create_basic_cluster(eks)
    principal = f"arn:aws:iam::000000000000:role/ns-{_uid()}"
    policy = ("arn:aws:eks::aws:cluster-access-policy/"
              "AmazonEKSEditPolicy")
    try:
        eks.create_access_entry(clusterName=cn, principalArn=principal)
        with pytest.raises(ClientError) as e:
            eks.associate_access_policy(
                clusterName=cn, principalArn=principal,
                policyArn=policy,
                accessScope={"type": "namespace"},  # missing namespaces
            )
        assert e.value.response["Error"]["Code"] == "InvalidParameterException"
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_eks_delete_access_entry_cascades_associated_policies(eks):
    cn = _create_basic_cluster(eks)
    principal = f"arn:aws:iam::000000000000:role/casc-{_uid()}"
    policy = ("arn:aws:eks::aws:cluster-access-policy/"
              "AmazonEKSViewPolicy")
    try:
        eks.create_access_entry(clusterName=cn, principalArn=principal)
        eks.associate_access_policy(
            clusterName=cn, principalArn=principal,
            policyArn=policy,
            accessScope={"type": "cluster", "namespaces": []},
        )
        eks.delete_access_entry(clusterName=cn, principalArn=principal)
        # Recreate to verify the policy was cascaded out (not lingering).
        eks.create_access_entry(clusterName=cn, principalArn=principal)
        listed = eks.list_associated_access_policies(
            clusterName=cn, principalArn=principal,
        )["associatedAccessPolicies"]
        assert listed == []
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# AssociateIdentityProviderConfig
# ---------------------------------------------------------------------------

def test_eks_identity_provider_config(eks):
    cn = f"idp-{_uid()}"
    eks.create_cluster(
        name=cn, roleArn="arn:aws:iam::000000000000:role/eks",
        resourcesVpcConfig={"subnetIds": ["subnet-1"]},
    )
    try:
        # 1. Associate OIDC config
        resp = eks.associate_identity_provider_config(
            clusterName=cn,
            oidc={
                "identityProviderConfigName": "cognito-idp",
                "issuerUrl": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_000000000",
                "clientId": "client-12345",
                "usernameClaim": "sub",
                "groupsClaim": "cognito:groups",
            },
            tags={"env": "test"}
        )
        upd = resp["update"]
        assert upd["type"] == "IdentityProviderConfigUpdate"
        assert upd["status"] in ("InProgress", "Successful")

        # 2. Describe OIDC config
        desc = eks.describe_identity_provider_config(
            clusterName=cn,
            identityProviderConfig={"type": "oidc", "name": "cognito-idp"}
        )
        oidc_desc = desc["identityProviderConfig"]["oidc"]
        assert oidc_desc["identityProviderConfigName"] == "cognito-idp"
        assert oidc_desc["clientId"] == "client-12345"
        assert oidc_desc["issuerUrl"] == "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_000000000"
        assert oidc_desc["status"] in ("CREATING", "ACTIVE")

        # 2b. List OIDC configs
        list_resp = eks.list_identity_provider_configs(clusterName=cn)
        assert "identityProviderConfigs" in list_resp
        configs = list_resp["identityProviderConfigs"]
        assert len(configs) == 1
        assert configs[0]["name"] == "cognito-idp"
        assert configs[0]["type"] == "oidc"

        # 3. Disassociate OIDC config
        dis_resp = eks.disassociate_identity_provider_config(
            clusterName=cn,
            identityProviderConfig={"type": "oidc", "name": "cognito-idp"}
        )
        dis_upd = dis_resp["update"]
        assert dis_upd["type"] == "IdentityProviderConfigUpdate"

        # 4. List after disassociate -> empty
        empty_resp = eks.list_identity_provider_configs(clusterName=cn)
        assert empty_resp["identityProviderConfigs"] == []

        # 5. List on unknown cluster -> ResourceNotFoundException
        with pytest.raises(ClientError) as exc:
            eks.list_identity_provider_configs(clusterName=f"ghost-{_uid()}")
        assert exc.value.response["Error"]["Code"] == "ResourceNotFoundException"

    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# IdP parity: cluster status, one-per-cluster, tag wiring
# ---------------------------------------------------------------------------

def _create_cluster_for_idp(eks, name):
    eks.create_cluster(
        name=name,
        roleArn="arn:aws:iam::000000000000:role/eks",
        resourcesVpcConfig={"subnetIds": ["subnet-1"]},
    )


def test_associate_idp_keeps_cluster_active(eks):
    """AssociateIdentityProviderConfigResponse is {update, tags} — cluster
    status must stay ACTIVE; UPDATING is never observable on the cluster."""
    cn = f"idp-status-{_uid()}"
    _create_cluster_for_idp(eks, cn)
    try:
        eks.associate_identity_provider_config(
            clusterName=cn,
            oidc={
                "identityProviderConfigName": "idp-1",
                "issuerUrl": "https://example/issuer",
                "clientId": "client-1",
            },
        )
        observed = set()
        for _ in range(5):
            observed.add(eks.describe_cluster(name=cn)["cluster"]["status"])
        assert "UPDATING" not in observed
        assert observed.issubset({"CREATING", "ACTIVE"})
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_only_one_oidc_idp_per_cluster(eks):
    """Real AWS rejects a second OIDC IdP regardless of the new name."""
    cn = f"idp-unique-{_uid()}"
    _create_cluster_for_idp(eks, cn)
    try:
        eks.associate_identity_provider_config(
            clusterName=cn,
            oidc={
                "identityProviderConfigName": "primary",
                "issuerUrl": "https://example/issuer",
                "clientId": "client-1",
            },
        )
        with pytest.raises(ClientError) as exc:
            eks.associate_identity_provider_config(
                clusterName=cn,
                oidc={
                    "identityProviderConfigName": "secondary",
                    "issuerUrl": "https://example/issuer2",
                    "clientId": "client-2",
                },
            )
        assert exc.value.response["Error"]["Code"] == "ResourceInUseException"
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


def test_idp_tags_returned_by_list_tags_for_resource(eks):
    """Tags set at associate time must be reachable via list_tags_for_resource
    on the identityProviderConfigArn, and the ARN must stop resolving after
    disassociate removes the local IdP config."""
    cn = f"idp-tags-{_uid()}"
    _create_cluster_for_idp(eks, cn)
    try:
        eks.associate_identity_provider_config(
            clusterName=cn,
            oidc={
                "identityProviderConfigName": "tag-idp",
                "issuerUrl": "https://example/issuer",
                "clientId": "client-1",
            },
            tags={"env": "test", "owner": "platform"},
        )
        desc = eks.describe_identity_provider_config(
            clusterName=cn,
            identityProviderConfig={"type": "oidc", "name": "tag-idp"},
        )
        arn = desc["identityProviderConfig"]["oidc"]["identityProviderConfigArn"]
        assert arn

        tags = eks.list_tags_for_resource(resourceArn=arn)["tags"]
        assert tags == {"env": "test", "owner": "platform"}

        eks.disassociate_identity_provider_config(
            clusterName=cn,
            identityProviderConfig={"type": "oidc", "name": "tag-idp"},
        )
        with pytest.raises(ClientError) as exc:
            eks.list_tags_for_resource(resourceArn=arn)
        assert exc.value.response["Error"]["Code"] == "ResourceNotFoundException"
    finally:
        try:
            eks.delete_cluster(name=cn)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Default node labels (Karpenter / topology-aware controllers)
# ---------------------------------------------------------------------------

def test_eks_collect_node_labels_emits_aws_topology_defaults():
    """AWS-default topology labels must be on every cluster, no opt-in needed."""
    from ministack.services import eks as eks_mod

    cluster = {"tags": {}}
    args = eks_mod._collect_node_labels(cluster)
    keyed = dict(arg.removeprefix("--node-label=").split("=", 1) for arg in args)

    assert "topology.kubernetes.io/region" in keyed
    assert "topology.kubernetes.io/zone" in keyed
    region = keyed["topology.kubernetes.io/region"]
    assert keyed["topology.kubernetes.io/zone"] == f"{region}a"


def test_eks_k3s_run_kwargs_appends_node_labels():
    """node_labels list flows into the k3s server command verbatim."""
    from ministack.services.eks import _k3s_run_kwargs

    run_kwargs = _k3s_run_kwargs(
        name="t",
        region=REGION,
        port=16443,
        node_labels=["--node-label=topology.kubernetes.io/zone=us-east-1a"],
    )
    assert "--node-label=topology.kubernetes.io/zone=us-east-1a" in run_kwargs["command"]
    # Existing server flags must still be present — refactor must not regress them.
    assert "server" in run_kwargs["command"]
    assert "--https-listen-port=6443" in run_kwargs["command"]


# ---------------------------------------------------------------------------
# DescribeCluster endpoint (host-published port)
# ---------------------------------------------------------------------------

def test_eks_cluster_endpoint_defaults_to_host_form():
    """Advertises the host-published port — reachable from the host
    (aws eks update-kubeconfig + kubectl), not a docker-internal IP."""
    from ministack.services import eks as eks_mod

    assert eks_mod._cluster_endpoint(16443) == "https://localhost:16443"


def test_eks_cluster_endpoint_honours_ministack_host(monkeypatch):
    """Host form uses MINISTACK_HOST so a remote-host deployment is reachable."""
    from ministack.services import eks as eks_mod

    monkeypatch.setattr(eks_mod, "_MINISTACK_HOST", "10.0.0.5")
    assert eks_mod._cluster_endpoint(16443) == "https://10.0.0.5:16443"


def test_eks_restore_state_normalizes_endpoint_to_localhost():
    """A persisted cluster restores with no running container, so its endpoint is
    normalized to the stable https://localhost:{port} form (not a dead container
    IP, and never empty — it is still reported ACTIVE)."""
    from ministack.services import eks as eks_mod

    eks_mod.reset()
    try:
        eks_mod._clusters["c-restore"] = {
            "name": "c-restore",
            "status": "ACTIVE",
            "_port": 16443,
            "endpoint": "https://172.18.0.9:6443",  # stale container IP from prev run
            "_docker_id": "deadbeef",
        }
        state = eks_mod.get_state()
        eks_mod.reset()

        eks_mod.restore_state(state)

        restored = eks_mod._clusters.get("c-restore")
        assert restored["endpoint"] == "https://localhost:16443"
        assert restored["_docker_id"] is None
        assert restored["status"] == "ACTIVE"  # endpoint stays non-empty for ACTIVE
    finally:
        eks_mod.reset()

# ---------------------------------------------------------------------------
# EKS Anywhere backend (experimental, EKS_BACKEND=eksanywhere)
# ---------------------------------------------------------------------------

def test_eksa_backend_env_normalization(monkeypatch):
    """EKS_BACKEND accepts eksanywhere / eks-anywhere; anything else stays k3s."""
    import importlib

    from ministack.services import eks as eks_mod

    monkeypatch.setenv("EKS_BACKEND", "eks-anywhere")
    importlib.reload(eks_mod)
    try:
        assert eks_mod._EKS_ANYWHERE_BACKEND is True
    finally:
        monkeypatch.setenv("EKS_BACKEND", "k3s")
        importlib.reload(eks_mod)
    assert eks_mod._EKS_ANYWHERE_BACKEND is False


def test_eksa_map_kubernetes_version_nearest_supported():
    """Unsupported EKS versions degrade to the nearest creatable EKS-A version
    instead of failing CreateCluster: highest <= requested, else the floor."""
    from ministack.services import eks_anywhere as eksa

    assert eksa.map_kubernetes_version("1.33") == "1.33"
    assert eksa.map_kubernetes_version("1.30") == "1.30"  # v0.26.x floor
    assert eksa.map_kubernetes_version("1.36") == "1.36"  # v0.26.x ceiling
    assert eksa.map_kubernetes_version("1.29") == eksa.SUPPORTED_K8S_VERSIONS[0]  # below floor
    assert eksa.map_kubernetes_version("1.37") == eksa.SUPPORTED_K8S_VERSIONS[-1]  # above ceiling


def test_eksa_cluster_config_yaml_shape():
    """The generated spec matches the documented minimal Docker-provider config."""
    import yaml

    from ministack.services import eks_anywhere as eksa

    docs = list(yaml.safe_load_all(eksa.cluster_config_yaml("mgmt", "1.33")))
    assert len(docs) == 2  # Cluster + DockerDatacenterConfig
    cfg = docs[0]
    assert cfg["apiVersion"] == "anywhere.eks.amazonaws.com/v1alpha1"
    assert cfg["kind"] == "Cluster"
    assert cfg["metadata"]["name"] == "mgmt"
    assert cfg["spec"]["kubernetesVersion"] == "1.33"
    assert cfg["spec"]["datacenterRef"] == {"kind": "DockerDatacenterConfig", "name": "mgmt"}
    assert cfg["spec"]["managementCluster"] == {"name": "mgmt"}
    assert cfg["spec"]["controlPlaneConfiguration"] == {"count": 1}

def test_eksa_resolve_binary_from_manifest():
    """The release manifest's latestVersion selects the linux tarball + its
    published sha256 (verified by the runner before extraction)."""
    from ministack.services import eks_anywhere as eksa

    manifest = """
spec:
  latestVersion: v0.21.0
  releases:
    - version: v0.20.1
      eksABinary:
        linux:
          uri: https://example.com/eksctl-anywhere-v0.20.1-linux-amd64.tar.gz
          sha256: aaa111
    - version: v0.21.0
      eksABinary:
        linux:
          uri: https://example.com/eksctl-anywhere-v0.21.0-linux-amd64.tar.gz
          sha256: bbb222
"""
    resolved = eksa.resolve_binary(manifest)
    assert resolved["url"] == "https://example.com/eksctl-anywhere-v0.21.0-linux-amd64.tar.gz"
    assert resolved["sha256"] == "bbb222"


def test_eksa_parse_kubeconfig():
    """endpoint + CA come straight from the generated kubeconfig."""
    from ministack.services import eks_anywhere as eksa

    kubeconfig = """
apiVersion: v1
kind: Config
clusters:
  - name: mgmt
    cluster:
      server: https://127.0.0.1:34567
      certificate-authority-data: Q0EtREFUQQ==
users: []
contexts: []
"""
    parsed = eksa.parse_kubeconfig(kubeconfig)
    assert parsed["endpoint"] == "https://127.0.0.1:34567"
    assert parsed["ca_data"] == "Q0EtREFUQQ=="


def test_eksa_runner_script_verbs():
    """Runner script fetches the tarball, verifies its published sha256,
    extracts the binary, then runs the requested verb against the cluster spec
    in /work."""
    from ministack.services import eks_anywhere as eksa

    binary = {"url": "https://example.com/eka.tar.gz", "sha256": "abc123"}
    create = eksa._runner_script(binary, "create", "mgmt")
    assert 'wget -qO /tmp/eksctl.tar.gz "$EKA_EKSCTL_URL"' in create
    assert 'wget -qO /tmp/eka.tar.gz "$EKA_BIN_URL"' in create
    assert '"$EKA_BIN_SHA256  /tmp/eka.tar.gz" | sha256sum -c -' in create
    assert "tar xzf /tmp/eka.tar.gz -C /usr/local/bin" in create
    assert "eksctl anywhere create cluster" in create  # plugin needs the parent CLI
    assert '"mgmt.yaml"' in create

    delete = eksa._runner_script(binary, "delete", "mgmt")
    assert "eksctl anywhere delete cluster" in delete


def test_eksa_provision_writes_spec_and_returns_kubeconfig_fields(monkeypatch, tmp_path):
    """provision() authors the cluster spec host-side, runs the helper detached,
    and returns docker_id/endpoint/ca_data parsed from the generated kubeconfig."""
    from ministack.services import eks_anywhere as eksa

    monkeypatch.setattr(eksa, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(eksa, "BINARY_URL", "https://example.com/eka.tar.gz")

    class FakeContainer:
        id = "helper123"
        status = "running"

        def reload(self):
            pass

    class FakeContainers:
        def run(self, **kwargs):
            # spec must exist before the helper boots
            spec = tmp_path / "eks-anywhere" / "us-east-1" / "mgmt" / "mgmt.yaml"
            assert spec.exists()
            assert "kubernetesVersion" in spec.read_text()
            # kubeconfig appears as soon as eksctl-anywhere finishes
            kc_dir = tmp_path / "eks-anywhere" / "us-east-1" / "mgmt" / "mgmt"
            kc_dir.mkdir(parents=True)
            (kc_dir / "mgmt-eks-a-cluster.kubeconfig").write_text(
                "clusters:\n"
                "  - name: mgmt\n"
                "    cluster:\n"
                "      server: https://127.0.0.1:34567\n"
                "      certificate-authority-data: Q0EtREFUQQ==\n"
            )
            return FakeContainer()

    class FakeClient:
        containers = FakeContainers()

    result = eksa.provision(FakeClient(), name="mgmt", region="us-east-1", requested_version="1.33")
    assert result["docker_id"] == "helper123"
    assert result["endpoint"] == "https://127.0.0.1:34567"
    assert result["ca_data"] == "Q0EtREFUQQ=="
    assert result["kubernetes_version"] == "1.33"


def test_eksa_delete_sweeps_children_by_name(monkeypatch, tmp_path):
    """Without a spec on disk the polite delete flow is skipped; the sweep removes
    the helper and any child container embedding the cluster name, leaving
    unrelated containers alone."""
    from ministack.services import eks_anywhere as eksa

    monkeypatch.setattr(eksa, "STATE_DIR", str(tmp_path))  # no spec anywhere

    removed = []

    class FakeC:
        def __init__(self, name):
            self.name = name

        def stop(self, timeout=None):
            pass

        def remove(self, v=False, force=False):
            removed.append(self.name)

    class FakeContainers:
        def list(self, all=False, filters=None):
            return [
                FakeC("ministack-eks-anywhere-us-east-1-mgmt"),
                FakeC("mgmt-cp-abc123"),
                FakeC("mgmt-etcd-xyz"),
                FakeC("unrelated-nginx"),
            ]

    class FakeClient:
        containers = FakeContainers()

    eksa.delete(FakeClient(), "mgmt")
    assert sorted(removed) == ["mgmt-cp-abc123", "mgmt-etcd-xyz", "ministack-eks-anywhere-us-east-1-mgmt"]


def test_eksa_provision_failure_sweeps_orphans(monkeypatch, tmp_path):
    """When eksctl exits without a valid kubeconfig, provision() raises AND
    force-removes the helper plus any partial children — a failed create must
    not leak containers (the ~10-container pileup of 2026-08-22)."""
    import pytest

    from ministack.services import eks_anywhere as eksa

    monkeypatch.setattr(eksa, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(eksa, "BINARY_URL", "https://example.com/eka.tar.gz")

    removed = []

    class FakeC:
        def __init__(self, name, status="running"):
            self.name = name
            self.status = status
            self.id = "id-" + name

        def reload(self):
            pass

        def logs(self, tail=0):
            return b"Error: validations failed"

        def stop(self, timeout=None):
            pass

        def remove(self, v=False, force=False):
            removed.append(self.name)

    helper = FakeC("ministack-eks-anywhere-us-east-1-mgmt", status="exited")

    class FakeContainers:
        def run(self, **kwargs):
            return helper  # eksctl failed before writing any kubeconfig

        def list(self, all=False, filters=None):
            return [helper, FakeC("mgmt-cp-partial"), FakeC("unrelated-nginx")]

    class FakeClient:
        containers = FakeContainers()

    with pytest.raises(RuntimeError, match="exited early"):
        eksa.provision(FakeClient(), name="mgmt", region="us-east-1", requested_version="1.36")

    assert "ministack-eks-anywhere-us-east-1-mgmt" in removed
    assert "mgmt-cp-partial" in removed
    assert "unrelated-nginx" not in removed


def test_eksa_standard_support_tier_follows_calendar():
    """Standard support = release + 14 months (EKS-A lifecycle doc): 1.33
    (released 2025-06) stays free through 2026-08-31, then needs a license;
    unknown versions never produce a false license warning."""
    import datetime as dt

    from ministack.services import eks_anywhere as eksa

    assert eksa.in_standard_support("1.33", today=dt.date(2026, 8, 1)) is True
    assert eksa.in_standard_support("1.33", today=dt.date(2026, 9, 15)) is False
    assert eksa._standard_support_cutoff("1.33") == dt.date(2026, 8, 31)
    # observed live: 1.30 requires a license token on 2026-08-22
    assert eksa.in_standard_support("1.30", today=dt.date(2026, 8, 22)) is False
    assert eksa.in_standard_support("1.36", today=dt.date(2026, 8, 22)) is True
    assert eksa.in_standard_support("99.99") is True  # unknown -> no false warning


def test_eksa_extended_versions_in_current_set():
    """The v0.26.x creatable set splits into community vs extended at call time."""
    import datetime as dt

    from ministack.services import eks_anywhere as eksa

    ext = eksa.extended_versions_in(today=dt.date(2026, 8, 22))
    free = [v for v in eksa.SUPPORTED_K8S_VERSIONS if v not in ext]
    assert ext == ["1.30", "1.31", "1.32"]
    assert free == ["1.33", "1.34", "1.35", "1.36"]


def test_eksa_available_mem_bytes_parses_proc(tmp_path):
    """MemAvailable comes back in bytes; unreadable/missing /proc yields None
    instead of raising (macOS dev machines)."""
    from ministack.services import eks_anywhere as eksa

    proc = tmp_path / "meminfo"
    proc.write_text(
        "MemTotal:       32610000 kB\n"
        "MemFree:         2000000 kB\n"
        "MemAvailable:   27000000 kB\n"
    )
    assert eksa.available_mem_bytes(str(proc)) == 27000000 * 1024
    missing = tmp_path / "nope"
    assert eksa.available_mem_bytes(str(missing)) is None


def test_eksa_cluster_config_with_oidc_documents():
    """IdP records become OIDCConfig documents wired via identityProviderRefs;
    without them the spec stays the minimal two-document form."""
    import yaml

    from ministack.services import eks_anywhere as eksa

    idps = [
        {"name": "corp", "issuerUrl": "https://localhost:4566/oidc", "clientId": "web-identity",
         "usernameClaim": "email"},
        {"name": "other", "issuerUrl": "https://other.example.com", "clientId": "c2"},
    ]
    docs = list(yaml.safe_load_all(eksa.cluster_config_yaml("mgmt", "1.36", identity_providers=idps)))
    assert len(docs) == 4  # Cluster + DockerDatacenterConfig + 2x OIDCConfig
    assert docs[0]["spec"]["identityProviderRefs"] == [
        {"kind": "OIDCConfig", "name": "corp"},
        {"kind": "OIDCConfig", "name": "other"},
    ]
    corp = docs[2]
    assert corp["kind"] == "OIDCConfig"
    assert corp["metadata"]["name"] == "corp"
    assert corp["spec"]["issuerUrl"] == "https://localhost:4566/oidc"
    assert corp["spec"]["clientId"] == "web-identity"
    assert corp["spec"]["usernameClaim"] == "email"
    assert docs[3]["spec"].get("usernameClaim") is None

    plain = list(yaml.safe_load_all(eksa.cluster_config_yaml("mgmt", "1.36")))
    assert len(plain) == 2 and "identityProviderRefs" not in plain[0]["spec"]


def test_eksa_apply_identity_providers_rewrites_spec_and_upgrades(monkeypatch, tmp_path):
    """apply_identity_providers() regenerates the on-disk spec with OIDCConfig
    docs (preserving the cluster's version) and runs `eksctl anywhere upgrade`."""
    from ministack.services import eks_anywhere as eksa

    monkeypatch.setattr(eksa, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(eksa, "BINARY_URL", "https://example.com/eka.tar.gz")

    base = tmp_path / "eks-anywhere" / "us-east-1" / "mgmt"
    base.mkdir(parents=True)
    (base / "mgmt.yaml").write_text(eksa.cluster_config_yaml("mgmt", "1.34"))

    removed = []
    captured = {}

    class FakeContainer:
        id = "up123"
        status = "exited"
        attrs = {"State": {"ExitCode": 0}}

        def reload(self):
            pass

        def logs(self, tail=0):
            return b"ok"

        def remove(self, v=False, force=False):
            removed.append("helper")

    class FakeContainers:
        def run(self, **kwargs):
            captured.update(kwargs)
            return FakeContainer()

        def list(self, all=False, filters=None):
            return []

    class FakeClient:
        containers = FakeContainers()

    eksa.apply_identity_providers(
        FakeClient(), name="mgmt", region="us-east-1",
        idp_records=[{"name": "corp", "issuerUrl": "https://issuer", "clientId": "cid"}],
    )

    assert removed == ["helper"]  # exited helper must not linger (409 on next apply)
    spec = (base / "mgmt.yaml").read_text()
    assert 'kubernetesVersion: "1.34"' in spec  # preserved from existing spec
    assert "kind: OIDCConfig" in spec
    assert "issuerUrl: https://issuer" in spec
    assert "eksctl anywhere upgrade cluster" in captured["command"][2]

