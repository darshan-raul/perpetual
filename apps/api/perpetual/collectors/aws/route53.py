"""Route 53 collector (IMPL_PLAN P2-02d, spec §8.1, §11).

Route 53 is global: it is read once per account, through `us-east-1`. DNS is
how users reach the DR Region, so the collector reads:

    ListHostedZones                         (paginated)  -> route53_hosted_zones
    GetHostedZone            per zone                    -> "_vpc_ids",
                                                            "_accelerated_recovery_status"
    ListResourceRecordSets   per zone       (paginated)  -> route53_record_sets
                                                            (+ "_hosted_zone_id")
    ListHealthChecks                        (paginated)  -> route53_health_checks
    ListTagsForResources     per 10 IDs                  -> "_tags"

Accelerated Recovery (spec §8.1) is reported per zone in `GetHostedZone`
under `Features.AcceleratedRecoveryStatus`. The collector stores the raw status;
the normalizer decides which statuses count as protected.

As in the ELB collector, detail results are added under `_` keys, and a failed
detail call leaves the key out so the value is unknown, not empty.
"""

from __future__ import annotations

from typing import Any

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope

# `ListTagsForResources` accepts at most 10 resource IDs per request (API limit).
LIST_TAGS_BATCH_SIZE = 10


class Route53Collector:
    """Reads hosted zones, their records, health checks and Accelerated Recovery status."""

    service = "route53"
    scope = CollectorScope.GLOBAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        route53 = recorder.client("route53")
        zones = recorder.list_pages(
            route53, "list_hosted_zones", "HostedZones", section="route53_hosted_zones"
        )
        for zone in zones:
            zone_id = bare_route53_id(str(zone["Id"]))
            _attach_zone_detail(recorder, route53, zone, zone_id)
            records = recorder.list_pages(
                route53,
                "list_resource_record_sets",
                "ResourceRecordSets",
                section="route53_record_sets",
                identities=[zone_id],
                HostedZoneId=zone_id,
            )
            # Records do not name their zone; the normalizer needs it for their ID.
            for record in records:
                record["_hosted_zone_id"] = zone_id

        health_checks = recorder.list_pages(
            route53, "list_health_checks", "HealthChecks", section="route53_health_checks"
        )

        _attach_tags(recorder, route53, zones, resource_type="hostedzone")
        _attach_tags(recorder, route53, health_checks, resource_type="healthcheck")


def bare_route53_id(zone_id: str) -> str:
    """`/hostedzone/Z123` -> `Z123`. Zone list calls return the prefixed form;
    health check IDs have no prefix and pass through unchanged."""
    return zone_id.removeprefix("/hostedzone/")


def _attach_zone_detail(
    recorder: CollectionRecorder, route53: Any, zone: dict[str, Any], zone_id: str
) -> None:
    """Add the private zone's VPCs and the raw Accelerated Recovery status."""
    response = recorder.call(route53, "get_hosted_zone", identities=[zone_id], Id=zone_id)
    if response is None:
        return  # both stay unknown
    zone["_vpc_ids"] = sorted(
        str(vpc["VPCId"]) for vpc in response.get("VPCs", []) if vpc.get("VPCId")
    )
    features = response.get("HostedZone", {}).get("Features", {})
    if features.get("AcceleratedRecoveryStatus") is not None:
        zone["_accelerated_recovery_status"] = str(features["AcceleratedRecoveryStatus"])


def _attach_tags(
    recorder: CollectionRecorder,
    route53: Any,
    items: list[dict[str, Any]],
    *,
    resource_type: str,
) -> None:
    """Add `_tags` to zones or health checks, asking for up to 10 IDs at a time."""
    item_by_id = {bare_route53_id(str(item["Id"])): item for item in items}
    ids = list(item_by_id)
    for start in range(0, len(ids), LIST_TAGS_BATCH_SIZE):
        batch = ids[start : start + LIST_TAGS_BATCH_SIZE]
        response = recorder.call(
            route53,
            "list_tags_for_resources",
            identities=batch,
            ResourceType=resource_type,
            ResourceIds=batch,
        )
        if response is None:
            continue
        for tag_set in response.get("ResourceTagSets", []):
            item = item_by_id.get(str(tag_set.get("ResourceId")))
            if item is not None:
                item["_tags"] = list(tag_set.get("Tags", []))
