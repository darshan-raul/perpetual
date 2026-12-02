"""Route 53 collector and normalizers (`P2-02d`, spec §8.1, §30, §76.1)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from botocore.stub import Stubber  # type: ignore[import-untyped]
from moto import mock_aws

from perpetual.collectors.aws import (
    GLOBAL_SCOPE,
    AccountRole,
    AccountSession,
    AccountTarget,
    CollectionRecorder,
    Route53Collector,
    botocore_client_config,
    open_account_session,
    plan_work,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import CoverageStatus, ScanStatus
from perpetual.models.properties.edge import (
    HealthCheckProperties,
    HostedZoneProperties,
    RecordSetProperties,
)
from perpetual.normalization.aws import (
    accelerated_recovery_from_status,
    import_aws_fixture_dict,
)

_ACCOUNT = "123456789012"
_REGION = "ap-south-1"
_RETRIES = load_config().limits.aws_retries
_AT = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _build_failover_dns() -> dict[str, str]:
    """A public zone with a health-checked failover record, plus a private zone."""
    route53 = boto3.client("route53", region_name="us-east-1")
    vpc_id = boto3.client("ec2", region_name=_REGION).create_vpc(CidrBlock="10.40.0.0/16")["Vpc"][
        "VpcId"
    ]

    public_zone = route53.create_hosted_zone(Name="example.com", CallerReference="public")[
        "HostedZone"
    ]["Id"].removeprefix("/hostedzone/")
    private_zone = route53.create_hosted_zone(
        Name="internal.example.com",
        CallerReference="private",
        HostedZoneConfig={"PrivateZone": True},
        VPC={"VPCRegion": _REGION, "VPCId": vpc_id},
    )["HostedZone"]["Id"].removeprefix("/hostedzone/")

    health_check_id = route53.create_health_check(
        CallerReference="checkout-primary",
        HealthCheckConfig={
            "Type": "HTTPS",
            "FullyQualifiedDomainName": "checkout-primary.example.com",
            "Port": 443,
            "ResourcePath": "/health",
        },
    )["HealthCheck"]["Id"]
    route53.change_tags_for_resource(
        ResourceType="healthcheck",
        ResourceId=health_check_id,
        AddTags=[{"Key": "Stack", "Value": "checkout"}],
    )
    route53.change_resource_record_sets(
        HostedZoneId=public_zone,
        ChangeBatch={
            "Changes": [
                {
                    "Action": "CREATE",
                    "ResourceRecordSet": {
                        "Name": "checkout.example.com",
                        "Type": "A",
                        "SetIdentifier": "primary",
                        "Failover": "PRIMARY",
                        "TTL": 60,
                        "HealthCheckId": health_check_id,
                        "ResourceRecords": [{"Value": "203.0.113.10"}],
                    },
                }
            ]
        },
    )
    return {
        "public_zone": public_zone,
        "private_zone": private_zone,
        "vpc": vpc_id,
        "health_check": health_check_id,
    }


def test_route53_runs_once_per_account_as_a_global_collector() -> None:
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION, "ap-southeast-1")),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_REGION),
        client_config=botocore_client_config(_RETRIES),
    )
    assert [item.region for item in plan_work([account], [Route53Collector()])] == [GLOBAL_SCOPE]


@mock_aws
def test_route53_scan_normalizes_zones_records_and_health_checks() -> None:
    ids = _build_failover_dns()
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION,)), _RETRIES)

    result = run_collection("scan-dns", [account], [Route53Collector()])

    assert result.status is ScanStatus.COMPLETED
    document = result.documents[_ACCOUNT]
    assert document["regions"] == {}  # everything is in the global section
    nodes = import_aws_fixture_dict(document, scan_id="scan-dns").nodes
    by_id = {node.id.rsplit("/", 1)[-1]: node for node in nodes if node.service == "route53"}

    private = by_id[ids["private_zone"]].typed_properties
    assert isinstance(private, HostedZoneProperties)
    assert private.private is True
    assert private.vpc_ids == [ids["vpc"]]
    assert private.accelerated_recovery_enabled is None  # public zones only

    health_check = by_id[ids["health_check"]]
    assert isinstance(health_check.typed_properties, HealthCheckProperties)
    assert health_check.typed_properties.check_type == "HTTPS"
    assert health_check.typed_properties.resource_path == "/health"
    assert health_check.tags == {"Stack": "checkout"}

    [failover] = [
        node.typed_properties
        for node in nodes
        if isinstance(node.typed_properties, RecordSetProperties)
        and node.typed_properties.routing_policy == "failover"
    ]
    assert failover.hosted_zone_id == ids["public_zone"]
    assert failover.failover_role == "PRIMARY"
    assert failover.health_check_id == ids["health_check"]


def _stubbed_recorder() -> tuple[CollectionRecorder, Any]:
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION,)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_REGION),
        client_config=botocore_client_config(_RETRIES),
    )
    route53 = account.client("route53", "us-east-1")
    recorder = CollectionRecorder(
        scan_id="scan-dns",
        account=account,
        region=GLOBAL_SCOPE,
        service="route53",
        now=lambda: _AT,
    )
    recorder.client = lambda service, region=None: route53  # type: ignore[method-assign]
    return recorder, route53


def _zone(zone_id: str, *, private: bool) -> dict[str, Any]:
    return {
        "Id": f"/hostedzone/{zone_id}",
        "Name": f"{zone_id.lower()}.example.com.",
        "CallerReference": zone_id,
        "Config": {"PrivateZone": private},
    }


def test_accelerated_recovery_status_is_read_from_get_hosted_zone() -> None:
    recorder, route53 = _stubbed_recorder()
    zone = _zone("ZPUBLIC", private=False)

    with Stubber(route53) as stubber:
        stubber.add_response(
            "list_hosted_zones",
            {
                "HostedZones": [zone],
                "IsTruncated": False,
                "MaxItems": "100",
                "Marker": "",
            },
        )
        stubber.add_response(
            "get_hosted_zone",
            {
                "HostedZone": {**zone, "Features": {"AcceleratedRecoveryStatus": "ENABLED"}},
                "DelegationSet": {"NameServers": ["ns-1.example.net"]},
            },
        )
        stubber.add_response(
            "list_resource_record_sets",
            {
                "ResourceRecordSets": [],
                "IsTruncated": False,
                "MaxItems": "300",
            },
        )
        stubber.add_response(
            "list_health_checks",
            {
                "HealthChecks": [],
                "IsTruncated": False,
                "MaxItems": "100",
                "Marker": "",
            },
        )
        stubber.add_response("list_tags_for_resources", {"ResourceTagSets": []})
        Route53Collector().collect(recorder)

    [stored] = recorder.sections["route53_hosted_zones"]
    assert stored["_accelerated_recovery_status"] == "ENABLED"
    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "global": recorder.sections,
    }
    [node] = import_aws_fixture_dict(document).nodes
    assert isinstance(node.typed_properties, HostedZoneProperties)
    assert node.typed_properties.accelerated_recovery_enabled is True


def test_failed_zone_detail_leaves_private_zone_vpcs_unknown() -> None:
    recorder, route53 = _stubbed_recorder()
    zone = _zone("ZPRIVATE", private=True)

    with Stubber(route53) as stubber:
        stubber.add_response(
            "list_hosted_zones",
            {
                "HostedZones": [zone],
                "IsTruncated": False,
                "MaxItems": "100",
                "Marker": "",
            },
        )
        stubber.add_client_error("get_hosted_zone", service_error_code="AccessDenied")
        stubber.add_response(
            "list_resource_record_sets",
            {
                "ResourceRecordSets": [],
                "IsTruncated": False,
                "MaxItems": "300",
            },
        )
        stubber.add_response(
            "list_health_checks",
            {
                "HealthChecks": [],
                "IsTruncated": False,
                "MaxItems": "100",
                "Marker": "",
            },
        )
        stubber.add_response("list_tags_for_resources", {"ResourceTagSets": []})
        Route53Collector().collect(recorder)

    [detail] = [r for r in recorder.coverage if r.checked_attributes == ["get_hosted_zone"]]
    assert detail.status is CoverageStatus.DENIED
    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "global": recorder.sections,
    }
    # Before this fix a private zone without `_vpc_ids` failed validation and
    # stopped the whole import; now its VPCs are unknown (spec §30).
    [node] = import_aws_fixture_dict(document).nodes
    assert isinstance(node.typed_properties, HostedZoneProperties)
    assert node.typed_properties.is_unknown("vpc_ids")


@pytest.mark.parametrize(
    ("status", "enabled"),
    [
        ("ENABLED", True),
        ("DISABLED", False),
        ("ENABLE_FAILED", False),
        ("ENABLING", None),
        ("DISABLING_HOSTED_ZONE_LOCKED", None),
        ("DISABLE_FAILED", None),
        (None, None),
    ],
)
def test_accelerated_recovery_statuses(status: str | None, enabled: bool | None) -> None:
    assert accelerated_recovery_from_status(status) is enabled
