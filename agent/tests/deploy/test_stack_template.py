"""deploy/aws/stack.yaml: the infrastructure guarantees Plan 3d Task 8 requires, checked on
the template itself (cfn-lint validates syntax and schema separately)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

TEMPLATE = Path(__file__).resolve().parents[3] / "deploy" / "aws" / "stack.yaml"


class _CfnLoader(yaml.SafeLoader):
    """Reads CloudFormation short-form tags (!Ref, !Sub, ...) as plain tagged values."""


def _tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> dict[str, Any]:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node)
    else:
        value = loader.construct_mapping(node)  # type: ignore[arg-type]  # a MappingNode here
    return {suffix: value}


_CfnLoader.add_multi_constructor("!", _tag)


@pytest.fixture(scope="module")
def template() -> dict[str, Any]:
    # _CfnLoader is a SafeLoader subclass: no arbitrary objects are constructed.
    loaded: dict[str, Any] = yaml.load(TEMPLATE.read_text(), Loader=_CfnLoader)
    return loaded


def _of_type(template: dict[str, Any], kind: str) -> dict[str, dict[str, Any]]:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == kind}


def test_only_https_and_acme_are_open_to_the_internet(template: dict[str, Any]) -> None:
    """Fails if any port other than 443/80 (SSH, Postgres, the API's 8000, the worker's 8081)
    is reachable from outside, or ingress is added through a separate rule resource."""
    (group,) = _of_type(template, "AWS::EC2::SecurityGroup").values()
    ports = sorted(
        (rule["IpProtocol"], rule["FromPort"], rule["ToPort"])
        for rule in group["Properties"]["SecurityGroupIngress"]
    )
    assert ports == [("tcp", 80, 80), ("tcp", 443, 443)]
    assert _of_type(template, "AWS::EC2::SecurityGroupIngress") == {}


def test_instance_metadata_requires_tokens_and_one_hop(template: dict[str, Any]) -> None:
    """Fails if IMDSv1 is allowed or containers (one extra hop) can reach the instance's
    credentials."""
    (launch,) = _of_type(template, "AWS::EC2::LaunchTemplate").values()
    options = launch["Properties"]["LaunchTemplateData"]["MetadataOptions"]
    assert (options["HttpTokens"], options["HttpPutResponseHopLimit"]) == ("required", 1)


def test_no_user_data_and_no_key_pair(template: dict[str, Any]) -> None:
    """Fails if bootstrap logic (or a secret) is hidden in UserData, or SSH keys are added."""
    (launch,) = _of_type(template, "AWS::EC2::LaunchTemplate").values()
    data = launch["Properties"]["LaunchTemplateData"]
    assert "UserData" not in data and "KeyName" not in data


def test_disks_are_encrypted_and_state_is_retained(template: dict[str, Any]) -> None:
    """Fails if a disk is unencrypted, or deleting the stack silently deletes the certificate
    volume, the image history or the release bundles."""
    (launch,) = _of_type(template, "AWS::EC2::LaunchTemplate").values()
    root = launch["Properties"]["LaunchTemplateData"]["BlockDeviceMappings"][0]["Ebs"]
    assert root["Encrypted"] is True
    for kind in ("AWS::EC2::Volume", "AWS::ECR::Repository", "AWS::S3::Bucket"):
        for name, resource in _of_type(template, kind).items():
            assert resource.get("DeletionPolicy") == "Retain", name
            assert resource.get("UpdateReplacePolicy") == "Retain", name
    (volume,) = _of_type(template, "AWS::EC2::Volume").values()
    assert volume["Properties"]["Encrypted"] is True


def test_images_are_immutable_and_the_bucket_is_private(template: dict[str, Any]) -> None:
    """Fails if a release tag can be overwritten, or the release bucket allows public or
    plaintext access."""
    (repository,) = _of_type(template, "AWS::ECR::Repository").values()
    assert repository["Properties"]["ImageTagMutability"] == "IMMUTABLE"
    (bucket,) = _of_type(template, "AWS::S3::Bucket").values()
    assert set(bucket["Properties"]["PublicAccessBlockConfiguration"].values()) == {True}
    (policy,) = _of_type(template, "AWS::S3::BucketPolicy").values()
    (statement,) = policy["Properties"]["PolicyDocument"]["Statement"]
    assert statement["Effect"] == "Deny"
    assert statement["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}


def test_host_role_is_scoped(template: dict[str, Any]) -> None:
    """Fails if the host role can pass roles, read any secret, pull any repository, or uses a
    wildcard resource beyond ecr:GetAuthorizationToken (account-level by design)."""
    (role,) = _of_type(template, "AWS::IAM::Role").values()
    assert "Policies" not in role["Properties"]  # no inline policy (cfn-guard rule)
    (policy,) = _of_type(template, "AWS::IAM::ManagedPolicy").values()
    assert policy["Properties"]["Roles"] == [{"Ref": "HostRole"}]
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    actions = {
        a
        for s in statements
        for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    }
    assert not any(a.startswith("iam:") for a in actions)
    wildcards = [s for s in statements if s["Resource"] == "*"]
    assert [s["Action"] for s in wildcards] == ["ecr:GetAuthorizationToken"]
    secret = next(s for s in statements if s["Action"] == "secretsmanager:GetSecretValue")
    assert secret["Resource"] == {"Ref": "ApplicationSecretArn"}
    trust = role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
    assert trust["Principal"] == {"Service": "ec2.amazonaws.com"}
    assert trust["Condition"]["StringEquals"]["aws:SourceAccount"] == {"Ref": "AWS::AccountId"}


def test_no_secret_values_in_parameters_or_outputs(template: dict[str, Any]) -> None:
    """Fails if a parameter takes a secret value (it would show in the console, API and
    change sets) instead of the secret's ARN, or an output exposes one."""
    for name in template["Parameters"]:
        assert not any(word in name.lower() for word in ("password", "token", "apikey", "key"))
    assert set(template["Outputs"]) == {
        "InstanceId",
        "PublicIp",
        "ImageRepositoryUri",
        "ReleaseBucketName",
        "DataVolumeId",
    }
