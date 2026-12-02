"""AWS Backup collector (`P2-04b`, spec §8, §51, §76.1).

moto cannot create recovery points, so the AWS answers are stubbed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from botocore.stub import Stubber  # type: ignore[import-untyped]

from perpetual.collectors.aws import (
    AccountRole,
    AccountSession,
    AccountTarget,
    BackupCollector,
    CollectionRecorder,
    botocore_client_config,
)
from perpetual.config import load_config
from perpetual.models.coverage import CoverageStatus
from perpetual.models.properties.backup import (
    BackupRecoveryPointProperties,
    BackupVaultProperties,
)
from perpetual.normalization.aws import import_aws_fixture_dict

_ACCOUNT = "123456789012"
_PRIMARY = "ap-south-1"
_DR = "ap-southeast-1"
_RETRIES = load_config().limits.aws_retries
_AT = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
_VAULT_ARN = f"arn:aws:backup:{_DR}:{_ACCOUNT}:backup-vault:dr-vault"
_SOURCE_VAULT = f"arn:aws:backup:{_PRIMARY}:{_ACCOUNT}:backup-vault:primary-vault"
_POINT_ARN = f"arn:aws:rds:{_DR}:{_ACCOUNT}:snapshot:awsbackup:copyjob-1"
_DB_ARN = f"arn:aws:rds:{_PRIMARY}:{_ACCOUNT}:db:orders"


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _run(points_response: dict[str, Any] | None) -> CollectionRecorder:
    """Collect in the DR Region; `points_response=None` stubs a denied listing."""
    account = AccountSession(
        target=AccountTarget(AccountRole.DR, (_DR,)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_DR),
        client_config=botocore_client_config(_RETRIES),
    )
    backup = account.client("backup", _DR)
    recorder = CollectionRecorder(
        scan_id="scan-backup", account=account, region=_DR, service="backup", now=lambda: _AT
    )
    recorder.client = lambda service, region=None: backup  # type: ignore[method-assign]
    vault = {
        "BackupVaultName": "dr-vault",
        "BackupVaultArn": _VAULT_ARN,
        "NumberOfRecoveryPoints": 1,
        "Locked": True,
    }
    with Stubber(backup) as stubber:
        stubber.add_response("list_backup_vaults", {"BackupVaultList": [vault]})
        if points_response is None:
            stubber.add_client_error(
                "list_recovery_points_by_backup_vault", service_error_code="AccessDeniedException"
            )
        else:
            stubber.add_response("list_recovery_points_by_backup_vault", points_response)
        BackupCollector().collect(recorder)
    return recorder


def _import(recorder: CollectionRecorder) -> list[Any]:
    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "regions": {_DR: recorder.sections},
    }
    return [node.typed_properties for node in import_aws_fixture_dict(document).nodes]


def test_cross_region_copy_is_normalized_with_its_source_vault() -> None:
    created = _AT - timedelta(hours=6)
    point = {
        "RecoveryPointArn": _POINT_ARN,
        "BackupVaultName": "dr-vault",
        "BackupVaultArn": _VAULT_ARN,
        "SourceBackupVaultArn": _SOURCE_VAULT,
        "ResourceArn": _DB_ARN,
        "ResourceType": "RDS",
        "Status": "COMPLETED",
        "CreationDate": created,
        "CompletionDate": created + timedelta(minutes=20),
        "IsEncrypted": True,
        "Lifecycle": {"DeleteAfterDays": 35},
    }

    properties = _import(_run({"RecoveryPoints": [point]}))

    [vault] = [p for p in properties if isinstance(p, BackupVaultProperties)]
    assert vault.locked is True
    [copy] = [p for p in properties if isinstance(p, BackupRecoveryPointProperties)]
    # A copy from a vault in another Region: what a Region recovery restores from.
    assert copy.source_vault_arn == _SOURCE_VAULT
    assert copy.protected_resource_arn == _DB_ARN
    assert copy.created_at == created  # bounds the RPO of a restore (spec §51)
    assert copy.delete_after_days == 35


def test_denied_recovery_point_listing_keeps_the_vault_and_is_not_authoritative() -> None:
    recorder = _run(None)

    [points] = [
        r
        for r in recorder.coverage
        if r.checked_attributes == ["list_recovery_points_by_backup_vault"]
    ]
    assert points.status is CoverageStatus.DENIED
    assert points.checked_identities == [_VAULT_ARN]
    # "No recovery points" cannot be concluded from a denied listing (§76.1).
    assert not points.is_authoritative
    [vault] = _import(recorder)
    assert isinstance(vault, BackupVaultProperties)
