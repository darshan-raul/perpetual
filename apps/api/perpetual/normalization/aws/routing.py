"""Normalizers for VPC routing: route tables, gateways, endpoints and TGW attachments.

These are the "way out" of a subnet (spec §8): a workload in a DR Region needs
a route to the internet (internet gateway or NAT), to AWS services (VPC
endpoints) or to other networks (Transit Gateway). Each function turns one raw
`ec2:Describe*` item into a `ResourceNode` with typed properties.

Input example (`ec2:DescribeRouteTables`, trimmed):

    {"RouteTableId": "rtb-1", "VpcId": "vpc-1",
     "Associations": [{"Main": false, "SubnetId": "subnet-a"}],
     "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "NatGatewayId": "nat-1"}]}
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from perpetual.ids import aws_id
from perpetual.models.properties import ResourceProperties
from perpetual.models.properties.network import (
    InternetGatewayProperties,
    NATGatewayProperties,
    Route,
    RouteTableProperties,
    TransitGatewayAttachmentProperties,
    VPCEndpointProperties,
)
from perpetual.models.resource import ResourceNode
from perpetual.normalization.aws._common import (
    aws_source_ref,
    ensure_aware_utc,
    tags_from_list,
)

_RouteTarget = Literal[
    "local",
    "internet-gateway",
    "nat-gateway",
    "transit-gateway",
    "vpc-endpoint",
    "vpc-peering",
    "network-interface",
    "other",
]
_AttachmentResource = Literal["vpc", "vpn", "direct-connect-gateway", "peering", "connect", "other"]
_EndpointType = Literal["Interface", "Gateway", "GatewayLoadBalancer", "Resource", "ServiceNetwork"]
_NatState = Literal["pending", "available", "deleting", "deleted", "failed"]

# AWS attachment resource types mapped onto the model's smaller vocabulary.
# Anything not listed (e.g. "vpn-concentrator", "network-function") is "other".
_ATTACHMENT_RESOURCE_TYPES: dict[str, _AttachmentResource] = {
    "vpc": "vpc",
    "vpn": "vpn",
    "direct-connect-gateway": "direct-connect-gateway",
    "peering": "peering",
    "tgw-peering": "peering",
    "connect": "connect",
}
_NAT_STATES: frozenset[str] = frozenset({"pending", "available", "deleting", "deleted", "failed"})
_ENDPOINT_TYPES: dict[str, _EndpointType] = {
    "Interface": "Interface",
    "Gateway": "Gateway",
    "GatewayLoadBalancer": "GatewayLoadBalancer",
    "Resource": "Resource",
    "ServiceNetwork": "ServiceNetwork",
}


def normalize_route_table(
    raw: Mapping[str, Any],
    *,
    account_id: str,
    region: str,
    collected_at: datetime,
    scan_id: str | None = None,
) -> ResourceNode:
    """Normalize one route table from `ec2:DescribeRouteTables`.

    A table is the VPC's *main* table when any association says `Main: true`;
    subnets without an explicit association use it (spec §8).
    """
    route_table_id = str(raw["RouteTableId"])
    associations = raw.get("Associations", [])
    subnet_ids = sorted({str(assoc["SubnetId"]) for assoc in associations if assoc.get("SubnetId")})
    typed = RouteTableProperties(
        route_table_id=route_table_id,
        vpc_id=str(raw["VpcId"]),
        main=any(bool(assoc.get("Main")) for assoc in associations),
        subnet_ids=subnet_ids,
        routes=[_parse_route(route) for route in raw.get("Routes", [])],
    )
    return _ec2_node(
        raw,
        resource_type="route-table",
        identifier=route_table_id,
        operation="ec2:DescribeRouteTables",
        typed=typed,
        account_id=account_id,
        region=region,
        collected_at=collected_at,
        scan_id=scan_id,
    )


def normalize_internet_gateway(
    raw: Mapping[str, Any],
    *,
    account_id: str,
    region: str,
    collected_at: datetime,
    scan_id: str | None = None,
) -> ResourceNode:
    """Normalize one internet gateway from `ec2:DescribeInternetGateways`."""
    gateway_id = str(raw["InternetGatewayId"])
    vpc_ids = sorted(
        {
            str(attachment["VpcId"])
            for attachment in raw.get("Attachments", [])
            if attachment.get("VpcId")
        }
    )
    typed = InternetGatewayProperties(internet_gateway_id=gateway_id, vpc_ids=vpc_ids)
    return _ec2_node(
        raw,
        resource_type="internet-gateway",
        identifier=gateway_id,
        operation="ec2:DescribeInternetGateways",
        typed=typed,
        account_id=account_id,
        region=region,
        collected_at=collected_at,
        scan_id=scan_id,
    )


def normalize_nat_gateway(
    raw: Mapping[str, Any],
    *,
    account_id: str,
    region: str,
    collected_at: datetime,
    scan_id: str | None = None,
) -> ResourceNode:
    """Normalize one NAT gateway from `ec2:DescribeNatGateways`.

    The state is kept because a `failed` or `deleted` NAT gateway still appears
    in the API for a while and must not count as a working route out.
    """
    nat_gateway_id = str(raw["NatGatewayId"])
    raw_state = raw.get("State")
    state: _NatState | None = raw_state if raw_state in _NAT_STATES else None
    connectivity: Literal["public", "private"] = (
        "private" if raw.get("ConnectivityType") == "private" else "public"
    )
    typed = NATGatewayProperties(
        nat_gateway_id=nat_gateway_id,
        subnet_id=raw.get("SubnetId"),
        connectivity=connectivity,
        state=state,
    )
    return _ec2_node(
        raw,
        resource_type="natgateway",
        identifier=nat_gateway_id,
        operation="ec2:DescribeNatGateways",
        typed=typed,
        account_id=account_id,
        region=region,
        collected_at=collected_at,
        scan_id=scan_id,
    )


def normalize_vpc_endpoint(
    raw: Mapping[str, Any],
    *,
    account_id: str,
    region: str,
    collected_at: datetime,
    scan_id: str | None = None,
) -> ResourceNode:
    """Normalize one VPC endpoint from `ec2:DescribeVpcEndpoints`.

    The service name keeps its Region (`com.amazonaws.ap-south-1.secretsmanager`):
    an endpoint in the DR VPC that still points at the primary Region's service
    does not help in a Region failure.
    """
    endpoint_id = str(raw["VpcEndpointId"])
    raw_type = str(raw.get("VpcEndpointType", ""))
    endpoint_type = _ENDPOINT_TYPES.get(raw_type)
    if endpoint_type is None:
        # Unlike TGW attachments there is no "other" type to fall back to, and
        # guessing would misdescribe how traffic reaches the service.
        raise ValueError(f"VPC endpoint {endpoint_id} has unknown type {raw_type!r}")
    # Resource and ServiceNetwork endpoints have no ServiceName; their ARN names the target.
    service_name = (
        raw.get("ServiceName")
        or raw.get("ServiceNetworkArn")
        or raw.get("ResourceConfigurationArn")
        or endpoint_type
    )
    typed = VPCEndpointProperties(
        vpc_endpoint_id=endpoint_id,
        vpc_id=str(raw["VpcId"]),
        service_name=str(service_name),
        endpoint_type=endpoint_type,
        subnet_ids=sorted(str(subnet) for subnet in raw.get("SubnetIds", [])),
        security_group_ids=sorted(
            str(group["GroupId"]) for group in raw.get("Groups", []) if group.get("GroupId")
        ),
        route_table_ids=sorted(str(table) for table in raw.get("RouteTableIds", [])),
        private_dns_enabled=bool(raw.get("PrivateDnsEnabled", False)),
    )
    return _ec2_node(
        raw,
        resource_type="vpc-endpoint",
        identifier=endpoint_id,
        operation="ec2:DescribeVpcEndpoints",
        typed=typed,
        account_id=account_id,
        region=region,
        collected_at=collected_at,
        scan_id=scan_id,
    )


def normalize_transit_gateway_attachment(
    raw: Mapping[str, Any],
    *,
    account_id: str,
    region: str,
    collected_at: datetime,
    scan_id: str | None = None,
) -> ResourceNode:
    """Normalize one attachment from `ec2:DescribeTransitGatewayAttachments`."""
    attachment_id = str(raw["TransitGatewayAttachmentId"])
    resource_type = _ATTACHMENT_RESOURCE_TYPES.get(str(raw.get("ResourceType", "")), "other")
    typed = TransitGatewayAttachmentProperties(
        attachment_id=attachment_id,
        transit_gateway_id=raw.get("TransitGatewayId"),
        resource_type=resource_type,
        resource_id=raw.get("ResourceId"),
        state=raw.get("State"),
    )
    return _ec2_node(
        raw,
        resource_type="transit-gateway-attachment",
        identifier=attachment_id,
        operation="ec2:DescribeTransitGatewayAttachments",
        typed=typed,
        account_id=account_id,
        region=region,
        collected_at=collected_at,
        scan_id=scan_id,
    )


def subnet_route_tables(route_tables: list[Mapping[str, Any]]) -> dict[str, str]:
    """Map each explicitly associated subnet ID to its route table ID.

    Subnets missing from the result use their VPC's main route table, which the
    subnet model expresses as `route_table_id=None`.
    """
    table_by_subnet: dict[str, str] = {}
    for table in route_tables:
        for association in table.get("Associations", []):
            subnet_id = association.get("SubnetId")
            if subnet_id:
                table_by_subnet[str(subnet_id)] = str(table["RouteTableId"])
    return table_by_subnet


def _parse_route(raw: Mapping[str, Any]) -> Route:
    """One route: where traffic goes (`destination`) and what carries it (`target`)."""
    destination = (
        raw.get("DestinationCidrBlock")
        or raw.get("DestinationIpv6CidrBlock")
        or raw.get("DestinationPrefixListId")
        or "unknown"
    )
    target_type, target_id = _route_target(raw)
    return Route(destination=str(destination), target_type=target_type, target_id=target_id)


# `GatewayId` is shared by internet gateways, gateway VPC endpoints and the
# VPC's own `local` route, so the ID prefix decides which one it is.
_GATEWAY_ID_PREFIXES: tuple[tuple[str, _RouteTarget], ...] = (
    ("igw-", "internet-gateway"),
    ("vpce-", "vpc-endpoint"),
)
# Other targets have their own response field.
_TARGET_FIELDS: tuple[tuple[str, _RouteTarget], ...] = (
    ("NatGatewayId", "nat-gateway"),
    ("TransitGatewayId", "transit-gateway"),
    ("VpcPeeringConnectionId", "vpc-peering"),
    ("NetworkInterfaceId", "network-interface"),
)


def _route_target(raw: Mapping[str, Any]) -> tuple[_RouteTarget, str | None]:
    """Classify a route's target from whichever target field AWS filled in."""
    gateway_id = raw.get("GatewayId")
    if gateway_id == "local":
        return "local", None
    if gateway_id:
        for prefix, target_type in _GATEWAY_ID_PREFIXES:
            if str(gateway_id).startswith(prefix):
                return target_type, str(gateway_id)
    for field_name, target_type in _TARGET_FIELDS:
        if raw.get(field_name):
            return target_type, str(raw[field_name])
    # Egress-only and carrier gateways, or a GatewayId with an unfamiliar prefix.
    other_id = gateway_id or raw.get("EgressOnlyInternetGatewayId") or raw.get("CarrierGatewayId")
    return "other", str(other_id) if other_id else None


def _ec2_node(
    raw: Mapping[str, Any],
    *,
    resource_type: str,
    identifier: str,
    operation: str,
    typed: ResourceProperties,
    account_id: str,
    region: str,
    collected_at: datetime,
    scan_id: str | None,
) -> ResourceNode:
    """The `ResourceNode` shared by every EC2 networking type in this module."""
    timestamp = ensure_aware_utc(collected_at)
    tags = tags_from_list(raw.get("Tags"))
    return ResourceNode(
        id=aws_id(account_id, region, "ec2", resource_type, identifier),
        provider="aws",
        service="ec2",
        resource_type=resource_type,
        account_id=account_id,
        region=region,
        name=tags.get("Name", identifier),
        arn=f"arn:aws:ec2:{region}:{account_id}:{resource_type}/{identifier}",
        tags=tags,
        properties={},
        typed_properties=typed,
        source_refs=[
            aws_source_ref(
                operation=operation,
                identifier=identifier,
                collected_at=timestamp,
                scan_id=scan_id,
            )
        ],
        discovered_at=timestamp,
    )
