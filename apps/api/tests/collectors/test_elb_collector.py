"""Load balancer collector (`P2-02c`, spec §8, §11, §30, §76.1)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from botocore.stub import Stubber  # type: ignore[import-untyped]
from moto import mock_aws

from perpetual.collectors.aws import (
    AccountRole,
    AccountSession,
    AccountTarget,
    CollectionRecorder,
    LoadBalancerCollector,
    botocore_client_config,
    open_account_session,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import CoverageStatus, ScanStatus
from perpetual.models.properties.elb import (
    ListenerProperties,
    LoadBalancerProperties,
    TargetGroupProperties,
)
from perpetual.normalization.aws import import_aws_fixture_dict

_ACCOUNT = "123456789012"
_REGION = "ap-south-1"
_RETRIES = load_config().limits.aws_retries
_AT = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _build_checkout_alb() -> dict[str, str]:
    """An internet-facing ALB with an HTTP listener forwarding to an IP target group."""
    ec2 = boto3.client("ec2", region_name=_REGION)
    elbv2 = boto3.client("elbv2", region_name=_REGION)
    vpc_id = ec2.create_vpc(CidrBlock="10.30.0.0/16")["Vpc"]["VpcId"]
    subnets = [
        ec2.create_subnet(VpcId=vpc_id, CidrBlock=cidr, AvailabilityZone=zone)["Subnet"]["SubnetId"]
        for cidr, zone in (("10.30.0.0/24", f"{_REGION}a"), ("10.30.1.0/24", f"{_REGION}b"))
    ]
    group_id = ec2.create_security_group(GroupName="alb", Description="alb", VpcId=vpc_id)[
        "GroupId"
    ]
    alb_arn = elbv2.create_load_balancer(
        Name="checkout-alb",
        Subnets=subnets,
        SecurityGroups=[group_id],
        Tags=[{"Key": "Stack", "Value": "checkout"}],
    )["LoadBalancers"][0]["LoadBalancerArn"]
    target_group_arn = elbv2.create_target_group(
        Name="checkout-tg", Protocol="HTTP", Port=8080, VpcId=vpc_id, TargetType="ip"
    )["TargetGroups"][0]["TargetGroupArn"]
    elbv2.register_targets(
        TargetGroupArn=target_group_arn, Targets=[{"Id": "10.30.0.10", "Port": 8080}]
    )
    listener_arn = elbv2.create_listener(
        LoadBalancerArn=alb_arn,
        Protocol="HTTP",
        Port=80,
        DefaultActions=[{"Type": "forward", "TargetGroupArn": target_group_arn}],
    )["Listeners"][0]["ListenerArn"]
    return {"alb": alb_arn, "target_group": target_group_arn, "listener": listener_arn}


@mock_aws
def test_elb_scan_normalizes_balancer_listener_and_targets() -> None:
    arns = _build_checkout_alb()
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION,)), _RETRIES)

    result = run_collection("scan-elb", [account], [LoadBalancerCollector()])

    assert result.status is ScanStatus.COMPLETED
    [listener_coverage] = [
        record for record in result.coverage if record.checked_attributes == ["describe_listeners"]
    ]
    # Coverage names the balancer whose listeners were listed (§76.1).
    assert listener_coverage.checked_identities == [arns["alb"]]

    nodes = import_aws_fixture_dict(result.documents[_ACCOUNT], scan_id="scan-elb").nodes
    by_arn = {node.arn: node for node in nodes}

    alb = by_arn[arns["alb"]]
    assert isinstance(alb.typed_properties, LoadBalancerProperties)
    assert alb.tags == {"Stack": "checkout"}

    listener = by_arn[arns["listener"]].typed_properties
    assert isinstance(listener, ListenerProperties)
    assert listener.port == 80

    target_group = by_arn[arns["target_group"]].typed_properties
    assert isinstance(target_group, TargetGroupProperties)
    assert target_group.registered_target_ids == ["10.30.0.10"]
    assert target_group.unknown_fields == []


def _stubbed_recorder() -> tuple[CollectionRecorder, Any]:
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION,)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_REGION),
        client_config=botocore_client_config(_RETRIES),
    )
    elbv2 = account.client("elbv2", _REGION)
    recorder = CollectionRecorder(
        scan_id="scan-elb",
        account=account,
        region=_REGION,
        service="elasticloadbalancing",
        now=lambda: _AT,
    )
    # The collector asks the recorder for its client; hand it the stubbed one.
    recorder.client = lambda service, region=None: elbv2  # type: ignore[method-assign]
    return recorder, elbv2


def _target_group(index: int) -> dict[str, Any]:
    return {
        "TargetGroupName": f"tg-{index}",
        "TargetGroupArn": (
            f"arn:aws:elasticloadbalancing:{_REGION}:{_ACCOUNT}:targetgroup/tg-{index}/{index:016x}"
        ),
        "TargetType": "ip",
    }


def test_tags_are_requested_in_batches_of_twenty() -> None:
    recorder, elbv2 = _stubbed_recorder()
    groups = [_target_group(index) for index in range(21)]
    arns = [group["TargetGroupArn"] for group in groups]

    with Stubber(elbv2) as stubber:
        stubber.add_response("describe_load_balancers", {"LoadBalancers": []})
        stubber.add_response("describe_target_groups", {"TargetGroups": groups})
        stubber.add_response(
            "describe_tags",
            {"TagDescriptions": [{"ResourceArn": arn} for arn in arns[:20]]},
            {"ResourceArns": arns[:20]},
        )
        stubber.add_response(
            "describe_tags",
            {"TagDescriptions": [{"ResourceArn": arns[20], "Tags": [{"Key": "k", "Value": "v"}]}]},
            {"ResourceArns": arns[20:]},
        )
        for _ in groups:
            stubber.add_response("describe_target_health", {"TargetHealthDescriptions": []})
        LoadBalancerCollector().collect(recorder)
        stubber.assert_no_pending_responses()

    assert recorder.sections["target_groups"][20]["_tags"] == [{"Key": "k", "Value": "v"}]
    # AWS omits `Tags` when a resource has none; that is still a real answer.
    assert recorder.sections["target_groups"][0]["_tags"] == []
    # An empty health response is a real answer too: this group has no targets.
    assert recorder.sections["target_groups"][0]["_registered_target_ids"] == []


def test_failed_target_health_leaves_targets_unknown_not_empty() -> None:
    recorder, elbv2 = _stubbed_recorder()
    group = _target_group(1)

    with Stubber(elbv2) as stubber:
        stubber.add_response("describe_load_balancers", {"LoadBalancers": []})
        stubber.add_response("describe_target_groups", {"TargetGroups": [group]})
        stubber.add_response(
            "describe_tags", {"TagDescriptions": [{"ResourceArn": group["TargetGroupArn"]}]}
        )
        stubber.add_client_error("describe_target_health", service_error_code="AccessDenied")
        LoadBalancerCollector().collect(recorder)

    [health] = [r for r in recorder.coverage if r.checked_attributes == ["describe_target_health"]]
    assert health.status is CoverageStatus.DENIED
    assert health.checked_identities == [group["TargetGroupArn"]]
    assert "_registered_target_ids" not in recorder.sections["target_groups"][0]

    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "regions": {_REGION: recorder.sections},
    }
    [node] = import_aws_fixture_dict(document).nodes
    assert isinstance(node.typed_properties, TargetGroupProperties)
    # Spec §30: missing evidence is UNKNOWN, never "known to have no targets".
    assert node.typed_properties.unknown_fields == ["registered_target_ids"]
    assert node.typed_properties.is_unknown("registered_target_ids")
