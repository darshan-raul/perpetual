"""ECS collector (IMPL_PLAN P2-03a, spec §11, §14.1, §67).

ECS services are the compute of the first slice: what must be running in the
DR Region, from which task definition, behind which target groups, with which
roles and secrets. Calls, per account and Region:

    ListClusters                               (paginated, ARNs only)
    DescribeClusters        per 100 ARNs       -> ecs_clusters
    ListServices            per cluster        (paginated, ARNs only)
    DescribeServices        per 10 ARNs        -> ecs_services
    DescribeTaskDefinition  per revision in use -> ecs_task_definitions
    DescribeScalableTargets (Application Auto Scaling, namespace "ecs")
                                               -> "_auto_scaling" on services

Only task-definition revisions that a service uses are described. Listing
every revision would return thousands of inactive ones that run nothing.

Secret handling (spec §67): task definitions carry environment variable
values, which often hold plaintext secrets. This collector keeps only the
variable *names* and drops every value before anything is stored. Matching
values against endpoints, ARNs and Region strings (to persist only the
matched fact) belongs to the P2-06 resolvers; see the decision log.
"""

from __future__ import annotations

from typing import Any

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope

# API limits on how many ARNs one describe call accepts.
DESCRIBE_CLUSTERS_BATCH_SIZE = 100
DESCRIBE_SERVICES_BATCH_SIZE = 10


class EcsCollector:
    """Reads ECS clusters, services, task definitions in use, and service auto scaling."""

    service = "ecs"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        ecs = recorder.client("ecs")
        cluster_arns = recorder.list_pages(ecs, "list_clusters", "clusterArns", section=None)
        _describe_clusters(recorder, ecs, [str(arn) for arn in cluster_arns])

        services: list[dict[str, Any]] = []
        for cluster_arn in cluster_arns:
            services.extend(_describe_services_in(recorder, ecs, str(cluster_arn)))

        task_definition_arns = sorted({str(service["taskDefinition"]) for service in services})
        for arn in task_definition_arns:
            _describe_task_definition(recorder, ecs, arn)

        _attach_auto_scaling(recorder, services)


def _describe_clusters(recorder: CollectionRecorder, ecs: Any, cluster_arns: list[str]) -> None:
    for start in range(0, len(cluster_arns), DESCRIBE_CLUSTERS_BATCH_SIZE):
        batch = cluster_arns[start : start + DESCRIBE_CLUSTERS_BATCH_SIZE]
        response = recorder.call(
            ecs, "describe_clusters", identities=batch, clusters=batch, include=["TAGS"]
        )
        if response is None:
            continue
        recorder.add_items("ecs_clusters", list(response.get("clusters", [])))
        recorder.record_item_failures("describe_clusters", response.get("failures", []))


def _describe_services_in(
    recorder: CollectionRecorder, ecs: Any, cluster_arn: str
) -> list[dict[str, Any]]:
    """Describe every service in one cluster; returns the stored service items."""
    service_arns = recorder.list_pages(
        ecs,
        "list_services",
        "serviceArns",
        section=None,
        identities=[cluster_arn],
        cluster=cluster_arn,
    )
    described: list[dict[str, Any]] = []
    for start in range(0, len(service_arns), DESCRIBE_SERVICES_BATCH_SIZE):
        batch = [str(arn) for arn in service_arns[start : start + DESCRIBE_SERVICES_BATCH_SIZE]]
        response = recorder.call(
            ecs,
            "describe_services",
            identities=batch,
            cluster=cluster_arn,
            services=batch,
            include=["TAGS"],
        )
        if response is None:
            continue
        services = list(response.get("services", []))
        recorder.add_items("ecs_services", services)
        recorder.record_item_failures("describe_services", response.get("failures", []))
        described.extend(services)
    return described


def _describe_task_definition(recorder: CollectionRecorder, ecs: Any, arn: str) -> None:
    response = recorder.call(
        ecs, "describe_task_definition", identities=[arn], taskDefinition=arn, include=["TAGS"]
    )
    if response is None:
        return
    task_definition = dict(response.get("taskDefinition", {}))
    if response.get("tags"):
        task_definition["tags"] = response["tags"]
    recorder.add_items("ecs_task_definitions", [drop_environment_values(task_definition)])


def drop_environment_values(task_definition: dict[str, Any]) -> dict[str, Any]:
    """Return a copy whose containers keep environment variable names only (spec §67).

    Example: `{"name": "DB_URL", "value": "postgres://user:pw@host"}` becomes
    `{"name": "DB_URL"}`. Secrets referenced through `secrets` stay, because
    those hold ARNs (`valueFrom`), never values.
    """
    containers: list[dict[str, Any]] = []
    for container in task_definition.get("containerDefinitions", []):
        names_only = [
            {"name": str(variable["name"])}
            for variable in container.get("environment", [])
            if variable.get("name")
        ]
        containers.append({**container, "environment": names_only})
    return {**task_definition, "containerDefinitions": containers}


def _attach_auto_scaling(recorder: CollectionRecorder, services: list[dict[str, Any]]) -> None:
    """Add `_auto_scaling` (min/max tasks) to each service, or None when it has none.

    Application Auto Scaling names an ECS service `service/<cluster>/<service>`.
    If the lookup fails, the key is left out entirely so the normalizer marks
    auto scaling unknown rather than "not configured" (spec §30).
    """
    if not services:
        return
    autoscaling = recorder.client("application-autoscaling")
    targets = recorder.list_pages(
        autoscaling,
        "describe_scalable_targets",
        "ScalableTargets",
        section=None,
        ServiceNamespace="ecs",
    )
    # `list_pages` just appended this call's coverage record. Only a complete
    # listing can show that a service has *no* scaling target.
    if not recorder.coverage[-1].is_authoritative:
        return

    limits_by_resource = {
        str(target["ResourceId"]): {
            "min_capacity": int(target["MinCapacity"]),
            "max_capacity": int(target["MaxCapacity"]),
        }
        for target in targets
        if target.get("ScalableDimension") == "ecs:service:DesiredCount"
    }
    for service in services:
        cluster_name = str(service["clusterArn"]).rsplit("/", 1)[-1]
        resource_id = f"service/{cluster_name}/{service['serviceName']}"
        service["_auto_scaling"] = limits_by_resource.get(resource_id)
