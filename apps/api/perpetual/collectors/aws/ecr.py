"""ECR collector (IMPL_PLAN P2-03c, spec §11).

A task can only start in the DR Region if its image exists in that Region's
registry. Replication is configured once per registry (not per repository),
and an image referenced by digest must already be there before failover.
Calls, per account and Region:

    DescribeRegistry                          -> ecr_registry (one item)
    DescribeRepositories     (paginated)      -> ecr_repositories
    ListTagsForResource      per repository   -> "_tags"
    DescribeImages           per repository   -> ecr_images (paginated)

Every image of every repository is described. A registry with many old images
produces many image records; narrowing this to the images task definitions
actually reference needs ECS results, which a collector does not see (each
collector only collects). The rule pack that consumes images (P4-02d) is the
place to decide whether that narrowing is worth it.
"""

from __future__ import annotations

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope


class EcrCollector:
    """Reads the ECR registry's replication rules, repositories, tags and images."""

    service = "ecr"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        ecr = recorder.client("ecr")
        registry = recorder.call(ecr, "describe_registry", identities=[recorder.account.account_id])
        if registry is not None:
            registry.pop("ResponseMetadata", None)
            recorder.add_items("ecr_registry", [registry])

        repositories = recorder.list_pages(
            ecr, "describe_repositories", "repositories", section="ecr_repositories"
        )
        for repository in repositories:
            arn = str(repository["repositoryArn"])
            name = str(repository["repositoryName"])
            tags = recorder.call(ecr, "list_tags_for_resource", identities=[arn], resourceArn=arn)
            if tags is not None:
                repository["_tags"] = list(tags.get("tags", []))
            recorder.list_pages(
                ecr,
                "describe_images",
                "imageDetails",
                section="ecr_images",
                operation_family="detail",
                identities=[arn],
                repositoryName=name,
            )
