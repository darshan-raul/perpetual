"""RDS and Aurora collector (`P2-04a`, spec §7, §11, §30, §76.1)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from moto import mock_aws

from perpetual.collectors.aws import (
    AccountRole,
    AccountTarget,
    RdsCollector,
    open_account_session,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import ScanStatus
from perpetual.models.properties.rds import (
    AuroraClusterProperties,
    RDSInstanceProperties,
    RDSSnapshotProperties,
)
from perpetual.normalization.aws import import_aws_fixture_dict

_ACCOUNT = "123456789012"
_REGION = "ap-south-1"
_DR = "ap-southeast-1"
_RETRIES = load_config().limits.aws_retries
_AT = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _build_databases() -> None:
    rds = boto3.client("rds", region_name=_REGION)
    rds.create_db_instance(
        DBInstanceIdentifier="checkout-db",
        Engine="postgres",
        DBInstanceClass="db.t3.micro",
        AllocatedStorage=20,
        MasterUsername="app",
        MasterUserPassword="not-a-real-password",
        BackupRetentionPeriod=7,
    )
    rds.create_db_snapshot(DBInstanceIdentifier="checkout-db", DBSnapshotIdentifier="pre-release")
    rds.create_global_cluster(GlobalClusterIdentifier="orders-global", Engine="aurora-postgresql")
    rds.create_db_cluster(
        DBClusterIdentifier="orders",
        Engine="aurora-postgresql",
        MasterUsername="app",
        MasterUserPassword="not-a-real-password",
        GlobalClusterIdentifier="orders-global",
    )
    rds.create_db_cluster_snapshot(
        DBClusterIdentifier="orders", DBClusterSnapshotIdentifier="orders-nightly"
    )
    # Neptune is served by the RDS API but is not an Aurora cluster.
    rds.create_db_cluster(DBClusterIdentifier="graph", Engine="neptune")


@mock_aws
def test_rds_scan_normalizes_instances_global_clusters_and_snapshots() -> None:
    _build_databases()
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION,)), _RETRIES)

    result = run_collection("scan-rds", [account], [RdsCollector()])

    assert result.status is ScanStatus.COMPLETED
    section = result.documents[_ACCOUNT]["regions"][_REGION]
    # Recorded, not forced into the Aurora model (which used to abort the import).
    assert [c["DBClusterIdentifier"] for c in section["rds_unmodeled_clusters"]] == ["graph"]

    nodes = import_aws_fixture_dict(result.documents[_ACCOUNT], scan_id="scan-rds").nodes
    [instance] = [
        n.typed_properties for n in nodes if isinstance(n.typed_properties, RDSInstanceProperties)
    ]
    assert isinstance(instance, RDSInstanceProperties)
    assert instance.engine == "postgres"
    assert instance.backup_retention_days == 7

    [cluster] = [
        n.typed_properties for n in nodes if isinstance(n.typed_properties, AuroraClusterProperties)
    ]
    assert isinstance(cluster, AuroraClusterProperties)
    assert cluster.global_cluster_identifier == "orders-global"
    assert cluster.global_cluster_role == "primary"

    snapshot_types = sorted(
        node.resource_type
        for node in nodes
        if isinstance(node.typed_properties, RDSSnapshotProperties)
        and node.name in {"pre-release", "orders-nightly"}
    )
    assert snapshot_types == ["cluster-snapshot", "snapshot"]


def _document(**section: Any) -> dict[str, Any]:
    return {"account_id": _ACCOUNT, "collected_at": _AT.isoformat(), "regions": {_REGION: section}}


def _instance(**extra: Any) -> dict[str, Any]:
    return {
        "DBInstanceIdentifier": "checkout-db",
        "DBInstanceArn": f"arn:aws:rds:{_REGION}:{_ACCOUNT}:db:checkout-db",
        "Engine": "postgres",
        "DBInstanceClass": "db.t3.micro",
        **extra,
    }


def test_backup_replication_regions_come_from_replication_arns() -> None:
    replication_arn = f"arn:aws:rds:{_DR}:{_ACCOUNT}:auto-backup:ab-abc123"
    document = _document(
        rds_instances=[
            _instance(
                DBInstanceAutomatedBackupsReplications=[
                    {"DBInstanceAutomatedBackupsArn": replication_arn}
                ]
            )
        ]
    )
    [node] = import_aws_fixture_dict(document).nodes
    assert isinstance(node.typed_properties, RDSInstanceProperties)
    assert node.typed_properties.replicated_automated_backup_regions == [_DR]


def test_global_member_with_unreadable_role_has_unknown_role() -> None:
    cluster = {
        "DBClusterIdentifier": "orders",
        "DBClusterArn": f"arn:aws:rds:{_REGION}:{_ACCOUNT}:cluster:orders",
        "Engine": "aurora-postgresql",
        "GlobalClusterIdentifier": "orders-global",
        # No `_global_cluster_role`: DescribeGlobalClusters failed.
    }
    [node] = import_aws_fixture_dict(_document(aurora_clusters=[cluster])).nodes
    assert isinstance(node.typed_properties, AuroraClusterProperties)
    assert node.typed_properties.global_cluster_identifier == "orders-global"
    assert node.typed_properties.is_unknown("global_cluster_role")
