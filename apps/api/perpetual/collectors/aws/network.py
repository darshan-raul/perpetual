"""VPC networking collector (IMPL_PLAN P2-02b, spec §8, §11, §14.1).

A DR Region needs its own network path: subnets, security groups that allow
the same flows, and a way out (NAT, internet gateway) or to AWS services (VPC
endpoints). Security group rules are also dependency evidence (spec §14.1).
This collector reads all of that for one account and Region.

Each operation is one paginated `ec2:Describe*` call. The raw items go into
the fixture section the P1b-03 normalizers read; each call gets its own
coverage record, so a denied `DescribeTransitGatewayAttachments` does not hide
the VPCs that were read successfully (spec §76.1).

Every call is read-only and needs only the `ec2:Describe*` permissions in the
P2-08 policy.
"""

from __future__ import annotations

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope

# (boto3 operation, response field holding the items, fixture section).
# The order is the order of the calls; it has no other meaning.
NETWORK_OPERATIONS: tuple[tuple[str, str, str], ...] = (
    ("describe_vpcs", "Vpcs", "vpcs"),
    ("describe_subnets", "Subnets", "subnets"),
    ("describe_route_tables", "RouteTables", "route_tables"),
    ("describe_internet_gateways", "InternetGateways", "internet_gateways"),
    ("describe_nat_gateways", "NatGateways", "nat_gateways"),
    ("describe_vpc_endpoints", "VpcEndpoints", "vpc_endpoints"),
    (
        "describe_transit_gateway_attachments",
        "TransitGatewayAttachments",
        "transit_gateway_attachments",
    ),
    ("describe_security_groups", "SecurityGroups", "security_groups"),
    # ENIs are collected raw now and normalized by their first consumer,
    # P2b-03 (mapping CloudTrail source IPs to compute); see the decision log.
    ("describe_network_interfaces", "NetworkInterfaces", "network_interfaces"),
)


class NetworkCollector:
    """Reads VPCs, subnets, routing, gateways, endpoints, TGW attachments, SGs and ENIs."""

    service = "ec2"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        ec2 = recorder.client("ec2")
        for operation, result_key, section in NETWORK_OPERATIONS:
            recorder.list_pages(ec2, operation, result_key, section=section)
