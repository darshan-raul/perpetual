"""VPC networking collector and routing normalizers (`P2-02b`, spec §8, §14.1, §76.1)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from botocore.stub import Stubber  # type: ignore[import-untyped]
from moto import mock_aws

from perpetual.collectors.aws import (
    NETWORK_OPERATIONS,
    AccountRole,
    AccountSession,
    AccountTarget,
    CollectionRecorder,
    NetworkCollector,
    botocore_client_config,
    open_account_session,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import CoverageStatus, ScanStatus
from perpetual.models.properties.network import (
    InternetGatewayProperties,
    NATGatewayProperties,
    RouteTableProperties,
    SubnetProperties,
    TransitGatewayAttachmentProperties,
    VPCEndpointProperties,
)
from perpetual.models.resource import ResourceNode
from perpetual.normalization.aws import (
    import_aws_fixture_dict,
    normalize_nat_gateway,
    normalize_route_table,
    normalize_transit_gateway_attachment,
    normalize_vpc_endpoint,
)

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


def _build_sandbox_network() -> dict[str, str]:
    """A small private-subnet network in moto: VPC, IGW, NAT, endpoint, TGW, SG."""
    ec2 = boto3.client("ec2", region_name=_REGION)
    vpc_id = ec2.create_vpc(CidrBlock="10.20.0.0/16")["Vpc"]["VpcId"]
    public_subnet = ec2.create_subnet(VpcId=vpc_id, CidrBlock="10.20.0.0/24")["Subnet"]["SubnetId"]
    private_subnet = ec2.create_subnet(VpcId=vpc_id, CidrBlock="10.20.1.0/24")["Subnet"]["SubnetId"]

    igw_id = ec2.create_internet_gateway()["InternetGateway"]["InternetGatewayId"]
    ec2.attach_internet_gateway(InternetGatewayId=igw_id, VpcId=vpc_id)
    allocation = ec2.allocate_address(Domain="vpc")["AllocationId"]
    nat_id = ec2.create_nat_gateway(SubnetId=public_subnet, AllocationId=allocation)["NatGateway"][
        "NatGatewayId"
    ]

    private_table = ec2.create_route_table(VpcId=vpc_id)["RouteTable"]["RouteTableId"]
    ec2.create_route(
        RouteTableId=private_table, DestinationCidrBlock="0.0.0.0/0", NatGatewayId=nat_id
    )
    ec2.associate_route_table(RouteTableId=private_table, SubnetId=private_subnet)

    endpoint_id = ec2.create_vpc_endpoint(
        VpcId=vpc_id,
        ServiceName=f"com.amazonaws.{_REGION}.s3",
        VpcEndpointType="Gateway",
        RouteTableIds=[private_table],
    )["VpcEndpoint"]["VpcEndpointId"]

    tgw_id = ec2.create_transit_gateway()["TransitGateway"]["TransitGatewayId"]
    attachment_id = ec2.create_transit_gateway_vpc_attachment(
        TransitGatewayId=tgw_id, VpcId=vpc_id, SubnetIds=[private_subnet]
    )["TransitGatewayVpcAttachment"]["TransitGatewayAttachmentId"]

    ec2.create_security_group(GroupName="checkout-app", Description="app", VpcId=vpc_id)
    return {
        "vpc": vpc_id,
        "private_subnet": private_subnet,
        "public_subnet": public_subnet,
        "private_table": private_table,
        "igw": igw_id,
        "nat": nat_id,
        "endpoint": endpoint_id,
        "attachment": attachment_id,
    }


def _node(nodes: list[ResourceNode], resource_type: str, identifier: str) -> ResourceNode:
    [match] = [
        node
        for node in nodes
        if node.resource_type == resource_type and node.id.endswith(f"/{identifier}")
    ]
    return match


@mock_aws
def test_network_scan_normalizes_routing_and_gateways() -> None:
    ids = _build_sandbox_network()
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION,)), _RETRIES)

    result = run_collection("scan-net", [account], [NetworkCollector()])

    assert result.status is ScanStatus.COMPLETED
    # One complete coverage record per Describe operation.
    assert sorted(record.checked_attributes[0] for record in result.coverage) == sorted(
        operation for operation, _, _ in NETWORK_OPERATIONS
    )
    document = result.documents[_ACCOUNT]
    # ENIs are kept raw for P2b-03 (the NAT gateway owns one).
    assert document["regions"][_REGION]["network_interfaces"]

    nodes = import_aws_fixture_dict(document, scan_id="scan-net").nodes

    private_subnet = _node(nodes, "subnet", ids["private_subnet"]).typed_properties
    assert isinstance(private_subnet, SubnetProperties)
    # Learned from the route table's association, not from a synthetic field.
    assert private_subnet.route_table_id == ids["private_table"]
    public_subnet = _node(nodes, "subnet", ids["public_subnet"]).typed_properties
    assert isinstance(public_subnet, SubnetProperties)
    assert public_subnet.route_table_id is None  # uses the VPC's main table

    table = _node(nodes, "route-table", ids["private_table"]).typed_properties
    assert isinstance(table, RouteTableProperties)
    assert table.subnet_ids == [ids["private_subnet"]]
    targets = {(route.destination, route.target_type, route.target_id) for route in table.routes}
    assert ("0.0.0.0/0", "nat-gateway", ids["nat"]) in targets
    assert ("10.20.0.0/16", "local", None) in targets

    igw = _node(nodes, "internet-gateway", ids["igw"]).typed_properties
    assert isinstance(igw, InternetGatewayProperties)
    assert igw.vpc_ids == [ids["vpc"]]

    nat = _node(nodes, "natgateway", ids["nat"]).typed_properties
    assert isinstance(nat, NATGatewayProperties)
    assert nat.subnet_id == ids["public_subnet"]

    endpoint = _node(nodes, "vpc-endpoint", ids["endpoint"]).typed_properties
    assert isinstance(endpoint, VPCEndpointProperties)
    assert endpoint.service_name == f"com.amazonaws.{_REGION}.s3"
    assert endpoint.endpoint_type == "Gateway"
    assert endpoint.route_table_ids == [ids["private_table"]]

    attachment = _node(nodes, "transit-gateway-attachment", ids["attachment"]).typed_properties
    assert isinstance(attachment, TransitGatewayAttachmentProperties)
    assert attachment.resource_type == "vpc"
    assert attachment.resource_id == ids["vpc"]

    assert any(node.resource_type == "security-group" for node in nodes)


def test_denied_operation_does_not_hide_the_rest_of_the_network() -> None:
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION,)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_REGION),
        client_config=botocore_client_config(_RETRIES),
    )
    ec2 = account.client("ec2", _REGION)
    recorder = CollectionRecorder(
        scan_id="scan-net",
        account=account,
        region=_REGION,
        service="ec2",
        now=lambda: _AT,
    )
    # The collector asks the recorder for its client; hand it the stubbed one.
    recorder.client = lambda service, region=None: ec2  # type: ignore[method-assign]

    with Stubber(ec2) as stubber:
        for operation, result_key, _ in NETWORK_OPERATIONS:
            if operation == "describe_transit_gateway_attachments":
                stubber.add_client_error(operation, service_error_code="UnauthorizedOperation")
            elif operation == "describe_vpcs":
                stubber.add_response(operation, {"Vpcs": [{"VpcId": "vpc-1"}]})
            else:
                stubber.add_response(operation, {result_key: []})
        NetworkCollector().collect(recorder)

    statuses = {record.checked_attributes[0]: record.status for record in recorder.coverage}
    assert statuses.pop("describe_transit_gateway_attachments") is CoverageStatus.DENIED
    assert set(statuses.values()) == {CoverageStatus.COMPLETE}
    assert recorder.sections["vpcs"] == [{"VpcId": "vpc-1"}]
    # Denied means unknown, never "no attachments": the section is empty and its
    # coverage is not authoritative, so absence cannot be confirmed (§76.1).
    assert recorder.sections["transit_gateway_attachments"] == []


# --- Normalizer edge cases ----------------------------------------------------


def _normalize(function: Any, raw: dict[str, Any]) -> Any:
    return function(raw, account_id=_ACCOUNT, region=_REGION, collected_at=_AT).typed_properties


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ({"GatewayId": "local"}, ("local", None)),
        ({"GatewayId": "igw-1"}, ("internet-gateway", "igw-1")),
        ({"GatewayId": "vpce-1"}, ("vpc-endpoint", "vpce-1")),
        ({"NatGatewayId": "nat-1"}, ("nat-gateway", "nat-1")),
        ({"TransitGatewayId": "tgw-1"}, ("transit-gateway", "tgw-1")),
        ({"VpcPeeringConnectionId": "pcx-1"}, ("vpc-peering", "pcx-1")),
        ({"NetworkInterfaceId": "eni-1"}, ("network-interface", "eni-1")),
        ({"EgressOnlyInternetGatewayId": "eigw-1"}, ("other", "eigw-1")),
    ],
)
def test_route_targets_are_classified(
    route: dict[str, str], expected: tuple[str, str | None]
) -> None:
    raw = {
        "RouteTableId": "rtb-1",
        "VpcId": "vpc-1",
        "Associations": [{"Main": True}],
        "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", **route}],
    }
    table = _normalize(normalize_route_table, raw)
    assert table.main is True
    [parsed] = table.routes
    assert (parsed.target_type, parsed.target_id) == expected


@pytest.mark.parametrize(
    ("aws_type", "model_type"),
    [("vpc", "vpc"), ("tgw-peering", "peering"), ("vpn-concentrator", "other")],
)
def test_transit_gateway_attachment_types(aws_type: str, model_type: str) -> None:
    raw = {
        "TransitGatewayAttachmentId": "tgw-attach-1",
        "TransitGatewayId": "tgw-1",
        "ResourceType": aws_type,
    }
    assert _normalize(normalize_transit_gateway_attachment, raw).resource_type == model_type


def test_unfamiliar_nat_state_stays_unknown() -> None:
    raw = {"NatGatewayId": "nat-1", "SubnetId": "subnet-1", "State": "something-new"}
    assert _normalize(normalize_nat_gateway, raw).state is None


def test_resource_endpoint_without_service_name_uses_its_arn() -> None:
    arn = f"arn:aws:vpc-lattice:{_REGION}:{_ACCOUNT}:resourceconfiguration/rcfg-1"
    raw = {
        "VpcEndpointId": "vpce-1",
        "VpcId": "vpc-1",
        "VpcEndpointType": "Resource",
        "ResourceConfigurationArn": arn,
    }
    assert _normalize(normalize_vpc_endpoint, raw).service_name == arn


def test_unknown_endpoint_type_is_rejected() -> None:
    raw = {"VpcEndpointId": "vpce-1", "VpcId": "vpc-1", "VpcEndpointType": "Teleport"}
    with pytest.raises(ValueError, match="unknown type 'Teleport'"):
        _normalize(normalize_vpc_endpoint, raw)
