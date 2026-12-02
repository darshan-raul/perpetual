"""Elastic Load Balancing (v2) collector (IMPL_PLAN P2-02c, spec §8, §11).

An ALB or NLB is usually a stack's front door: Route 53 points at it, its
listeners hold the ACM certificates, and its target groups lead to the ECS
services behind it. A DR Region needs its own load balancer with the same
listeners and certificates, so all of these are collected.

Calls, for one account and Region:

    DescribeLoadBalancers                  (paginated)  -> load_balancers
    DescribeTargetGroups                   (paginated)  -> target_groups
    DescribeListeners       per balancer   (paginated)  -> listeners
    DescribeTags            per 20 ARNs                 -> "_tags" on each item
    DescribeTargetHealth    per target group            -> "_registered_target_ids"

The two detail results are added to the raw items under keys starting with
`_`, the convention recorded fixtures already use for data that comes from a
second API call. When a detail call fails the key is left out, so the
normalizer reports the detail as unknown rather than empty (spec §30, §76.1).
"""

from __future__ import annotations

from typing import Any

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope

# `DescribeTags` accepts at most 20 resource ARNs per request (an AWS API limit,
# not a tuning value).
DESCRIBE_TAGS_BATCH_SIZE = 20


class LoadBalancerCollector:
    """Reads ALBs/NLBs, their listeners, target groups, tags and registered targets."""

    service = "elasticloadbalancing"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        elbv2 = recorder.client("elbv2")
        load_balancers = recorder.list_pages(
            elbv2, "describe_load_balancers", "LoadBalancers", section="load_balancers"
        )
        target_groups = recorder.list_pages(
            elbv2, "describe_target_groups", "TargetGroups", section="target_groups"
        )

        for load_balancer in load_balancers:
            arn = str(load_balancer["LoadBalancerArn"])
            recorder.list_pages(
                elbv2,
                "describe_listeners",
                "Listeners",
                section="listeners",
                identities=[arn],
                LoadBalancerArn=arn,
            )

        _attach_tags(recorder, elbv2, load_balancers, arn_key="LoadBalancerArn")
        _attach_tags(recorder, elbv2, target_groups, arn_key="TargetGroupArn")
        _attach_registered_targets(recorder, elbv2, target_groups)


def _attach_tags(
    recorder: CollectionRecorder,
    elbv2: Any,
    items: list[dict[str, Any]],
    *,
    arn_key: str,
) -> None:
    """Add each item's tags as `_tags`, asking for up to 20 ARNs at a time.

    The items are the same dictionaries already stored in the recorder's
    sections, so adding a key here updates the recorded document too.
    """
    item_by_arn = {str(item[arn_key]): item for item in items}
    arns = list(item_by_arn)
    for start in range(0, len(arns), DESCRIBE_TAGS_BATCH_SIZE):
        batch = arns[start : start + DESCRIBE_TAGS_BATCH_SIZE]
        response = recorder.call(elbv2, "describe_tags", identities=batch, ResourceArns=batch)
        if response is None:
            continue  # coverage records the failure; these items keep no `_tags`
        for description in response.get("TagDescriptions", []):
            item = item_by_arn.get(str(description.get("ResourceArn")))
            if item is not None:
                item["_tags"] = list(description.get("Tags", []))


def _attach_registered_targets(
    recorder: CollectionRecorder,
    elbv2: Any,
    target_groups: list[dict[str, Any]],
) -> None:
    """Add the IDs of every registered target (healthy or not) as `_registered_target_ids`.

    A target ID is an instance ID, an IP address, a Lambda ARN or an ALB ARN,
    depending on the group's target type.
    """
    for target_group in target_groups:
        arn = str(target_group["TargetGroupArn"])
        response = recorder.call(
            elbv2, "describe_target_health", identities=[arn], TargetGroupArn=arn
        )
        if response is None:
            continue  # unknown, not "no targets"
        target_ids = [
            str(description["Target"]["Id"])
            for description in response.get("TargetHealthDescriptions", [])
            if description.get("Target", {}).get("Id")
        ]
        target_group["_registered_target_ids"] = sorted(set(target_ids))
