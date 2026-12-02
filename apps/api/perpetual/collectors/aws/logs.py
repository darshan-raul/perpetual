"""CloudWatch Logs collector (IMPL_PLAN P2-03g, spec §11, §24.1).

Logging is out of RTO scope by default (spec §24.1): it is shown and assessed,
never blocking. The facts that matter are encryption (a KMS key the DR Region
cannot use), retention, and subscription filters that ship logs to a
destination in the failing Region. Calls, per account and Region:

    DescribeLogGroups            (paginated)          -> log_groups
    DescribeSubscriptionFilters  per group (paginated) -> "_subscription_destination_arns"
    ListTagsForResource          per group             -> "_tags"

Accounts often have thousands of log groups, so this collector makes two calls
per group; that cost is accepted for now and revisited if real scans show it.
"""

from __future__ import annotations

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope


class LogGroupCollector:
    """Reads CloudWatch Logs log groups, their subscription destinations and tags."""

    service = "logs"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        logs = recorder.client("logs")
        groups = recorder.list_pages(logs, "describe_log_groups", "logGroups", section="log_groups")
        for group in groups:
            name = str(group["logGroupName"])
            filters = recorder.list_pages(
                logs,
                "describe_subscription_filters",
                "subscriptionFilters",
                section=None,
                operation_family="detail",
                identities=[name],
                logGroupName=name,
            )
            # Only a complete listing can show that a group has no subscriptions.
            if recorder.coverage[-1].is_authoritative:
                group["_subscription_destination_arns"] = sorted(
                    {str(f["destinationArn"]) for f in filters if f.get("destinationArn")}
                )

            # `logGroupArn` is the ARN without the trailing ":*" that `arn` carries.
            group_arn = group.get("logGroupArn")
            if group_arn:
                tags = recorder.call(
                    logs, "list_tags_for_resource", identities=[name], resourceArn=group_arn
                )
                if tags is not None:
                    group["_tags"] = dict(tags.get("tags", {}))
