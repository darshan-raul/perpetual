"""KMS and IAM collectors (`P2-03f`, spec §11, §14.1, XREG-KMS-003, XREG-IAM-002)."""

from __future__ import annotations

import json

import boto3  # type: ignore[import-untyped]
import pytest
from moto import mock_aws

from perpetual.collectors.aws import (
    AccountRole,
    AccountTarget,
    IamCollector,
    KmsCollector,
    default_policy_document,
    open_account_session,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import ScanStatus
from perpetual.models.properties.supporting import (
    IAMPolicyProperties,
    IAMRoleProperties,
    KMSKeyProperties,
)
from perpetual.normalization.aws import import_aws_fixture_dict

_ACCOUNT = "123456789012"
_REGION = "ap-south-1"
_DR = "ap-southeast-1"
_RETRIES = load_config().limits.aws_retries


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@mock_aws
def test_kms_scan_reads_aliases_tags_and_multi_region_replicas() -> None:
    kms = boto3.client("kms", region_name=_REGION)
    single = kms.create_key(Tags=[{"TagKey": "Stack", "TagValue": "checkout"}])["KeyMetadata"]
    kms.create_alias(AliasName="alias/checkout-primary", TargetKeyId=single["KeyId"])
    multi = kms.create_key(MultiRegion=True)["KeyMetadata"]
    kms.replicate_key(KeyId=multi["KeyId"], ReplicaRegion=_DR)
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION, _DR)), _RETRIES)

    result = run_collection("scan-kms", [account], [KmsCollector()])

    assert result.status is ScanStatus.COMPLETED
    nodes = import_aws_fixture_dict(result.documents[_ACCOUNT], scan_id="scan-kms").nodes
    keys = {
        (node.region, node.typed_properties.key_id): node
        for node in nodes
        if isinstance(node.typed_properties, KMSKeyProperties)
    }

    aliased = keys[(_REGION, single["KeyId"])]
    assert isinstance(aliased.typed_properties, KMSKeyProperties)
    assert aliased.typed_properties.aliases == ["alias/checkout-primary"]
    assert aliased.tags == {"Stack": "checkout"}

    primary = keys[(_REGION, multi["KeyId"])].typed_properties
    replica = keys[(_DR, multi["KeyId"])].typed_properties
    assert isinstance(primary, KMSKeyProperties)
    assert isinstance(replica, KMSKeyProperties)
    # The DR Region can decrypt only because the replica exists there (XREG-KMS-003).
    assert primary.multi_region_role == "PRIMARY"
    assert primary.replica_regions == [_DR]
    assert replica.multi_region_role == "REPLICA"


@mock_aws
def test_iam_scan_reads_roles_with_all_policy_kinds_in_one_operation() -> None:
    iam = boto3.client("iam", region_name="us-east-1")
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "ecs-tasks.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    iam.create_role(
        RoleName="checkout-task",
        AssumeRolePolicyDocument=json.dumps(trust),
        Tags=[{"Key": "Stack", "Value": "checkout"}],
    )
    read_receipts = {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::receipts/*"}
        ],
    }
    policy_arn = iam.create_policy(
        PolicyName="checkout-s3-read", PolicyDocument=json.dumps(read_receipts)
    )["Policy"]["Arn"]
    iam.attach_role_policy(RoleName="checkout-task", PolicyArn=policy_arn)
    connect_db = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "rds-db:connect",
                "Resource": f"arn:aws:rds-db:{_REGION}:{_ACCOUNT}:dbuser:db-ABC/app",
            }
        ],
    }
    iam.put_role_policy(
        RoleName="checkout-task", PolicyName="db", PolicyDocument=json.dumps(connect_db)
    )
    profile_arn = iam.create_instance_profile(InstanceProfileName="checkout")["InstanceProfile"][
        "Arn"
    ]
    iam.add_role_to_instance_profile(InstanceProfileName="checkout", RoleName="checkout-task")
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION,)), _RETRIES)
    called: list[str] = []
    account.session.events.register(
        "before-call.iam", lambda model, **_: called.append(str(model.name))
    )

    result = run_collection("scan-iam", [account], [IamCollector()])

    assert result.status is ScanStatus.COMPLETED
    # Two paginated calls cover every role and policy, not several per role.
    assert called == ["GetAccountAuthorizationDetails", "GetAccountAuthorizationDetails"]

    nodes = import_aws_fixture_dict(result.documents[_ACCOUNT], scan_id="scan-iam").nodes
    [role_node] = [n for n in nodes if isinstance(n.typed_properties, IAMRoleProperties)]
    role = role_node.typed_properties
    assert isinstance(role, IAMRoleProperties)
    assert role_node.tags == {"Stack": "checkout"}
    assert role.trusted_principals == ["ecs-tasks.amazonaws.com"]
    assert role.attached_policy_arns == [policy_arn]
    assert role.instance_profile_arns == [profile_arn]
    [inline] = role.inline_policy_statements
    assert inline.actions == ["rds-db:connect"]

    [policy] = [
        n.typed_properties for n in nodes if isinstance(n.typed_properties, IAMPolicyProperties)
    ]
    assert isinstance(policy, IAMPolicyProperties)
    [statement] = policy.statements
    assert statement.actions == ["s3:GetObject"]


def test_default_policy_document_picks_the_active_version() -> None:
    policy = {
        "PolicyVersionList": [
            {"VersionId": "v1", "IsDefaultVersion": False, "Document": {"old": True}},
            {"VersionId": "v2", "IsDefaultVersion": True, "Document": {"new": True}},
        ]
    }
    assert default_policy_document(policy) == {"new": True}
    assert default_policy_document({}) is None
