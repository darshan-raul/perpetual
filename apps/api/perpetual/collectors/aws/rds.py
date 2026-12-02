"""RDS and Aurora collector (IMPL_PLAN P2-04a, spec §7, §11).

Databases decide most of a stack's RPO: where a copy of the data exists in
the DR Region (a read replica, an Aurora global database secondary, a
cross-Region automated backup or snapshot copy) and how old it is. Calls,
per account and Region:

    DescribeDBInstances          (paginated)  -> rds_instances
    DescribeDBClusters           (paginated)  -> aurora_clusters
    DescribeGlobalClusters       (paginated)  -> "_global_cluster_role" per cluster
    DescribeDBSnapshots          (paginated)  -> rds_snapshots
    DescribeDBClusterSnapshots   (paginated)  -> rds_snapshots

Cross-Region automated backups need no extra call: each instance lists its
replications, and every replication ARN names its destination Region.

The RDS API also returns resources Perpetual does not model yet: Neptune and
DocumentDB instances and clusters, and Multi-AZ DB clusters (non-Aurora
engines). They go into `rds_unmodeled_instances` / `rds_unmodeled_clusters`
unchanged, so their presence is recorded instead of silently lost
(spec §76.1), and one of them can no longer abort the import by failing the
Aurora model.
"""

from __future__ import annotations

from typing import Any

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope

# Engines served by the RDS API that are other services with their own model
# (DocumentDB and Neptune; P2c in M3).
UNMODELED_ENGINES = frozenset({"docdb", "neptune"})
AURORA_ENGINES = frozenset({"aurora-mysql", "aurora-postgresql"})


class RdsCollector:
    """Reads RDS instances, Aurora clusters with global roles, and snapshots."""

    service = "rds"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        rds = recorder.client("rds")
        instances = recorder.list_pages(rds, "describe_db_instances", "DBInstances", section=None)
        for instance in instances:
            if str(instance.get("Engine")) in UNMODELED_ENGINES:
                recorder.add_items("rds_unmodeled_instances", [instance])
            else:
                recorder.add_items("rds_instances", [instance])

        clusters = recorder.list_pages(rds, "describe_db_clusters", "DBClusters", section=None)
        aurora_clusters: list[dict[str, Any]] = []
        for cluster in clusters:
            if str(cluster.get("Engine")) in AURORA_ENGINES:
                aurora_clusters.append(cluster)
            else:
                recorder.add_items("rds_unmodeled_clusters", [cluster])
        recorder.add_items("aurora_clusters", aurora_clusters)
        _attach_global_roles(recorder, rds, aurora_clusters)

        recorder.list_pages(rds, "describe_db_snapshots", "DBSnapshots", section="rds_snapshots")
        recorder.list_pages(
            rds, "describe_db_cluster_snapshots", "DBClusterSnapshots", section="rds_snapshots"
        )


def _attach_global_roles(
    recorder: CollectionRecorder, rds: Any, clusters: list[dict[str, Any]]
) -> None:
    """Add `_global_cluster_role` ("primary"/"secondary") to global database members.

    A cluster already names its global cluster (`GlobalClusterIdentifier`);
    only the writer/reader role needs `DescribeGlobalClusters`. If that call
    fails, the role is left out and the normalizer marks it unknown.
    """
    members = [cluster for cluster in clusters if cluster.get("GlobalClusterIdentifier")]
    if not members:
        return
    global_clusters = recorder.list_pages(
        rds, "describe_global_clusters", "GlobalClusters", section=None
    )
    if not recorder.coverage[-1].is_authoritative:
        return
    is_writer_by_arn: dict[str, bool] = {}
    for global_cluster in global_clusters:
        for member in global_cluster.get("GlobalClusterMembers", []):
            is_writer_by_arn[str(member["DBClusterArn"])] = bool(member.get("IsWriter"))
    for cluster in members:
        is_writer = is_writer_by_arn.get(str(cluster.get("DBClusterArn")))
        if is_writer is not None:
            cluster["_global_cluster_role"] = "primary" if is_writer else "secondary"
