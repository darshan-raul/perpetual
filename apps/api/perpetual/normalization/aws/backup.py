"""Normalizers for AWS Backup vaults and recovery points (spec §8, §51).

Input examples (trimmed):

    ListBackupVaults:   {"BackupVaultName": "dr-vault", "EncryptionKeyArn": "...",
                         "NumberOfRecoveryPoints": 12, "Locked": false}
    ListRecoveryPointsByBackupVault:
        {"RecoveryPointArn": "arn:aws:rds:ap-southeast-1:...:snapshot:awsbackup:job-1",
         "BackupVaultName": "dr-vault", "ResourceArn": "arn:aws:rds:...:db:orders",
         "ResourceType": "RDS", "Status": "COMPLETED",
         "CreationDate": datetime, "SourceBackupVaultArn": "arn:...:ap-south-1:..."}

A point with `SourceBackupVaultArn` is a copy from another vault: when that
vault is in another Region, this is the cross-Region copy a Region recovery
restores from.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from perpetual.ids import aws_id
from perpetual.models.properties.backup import (
    BackupRecoveryPointProperties,
    BackupVaultProperties,
)
from perpetual.models.resource import ResourceNode
from perpetual.normalization.aws._common import (
    aws_source_ref,
    ensure_aware_utc,
    parse_aws_datetime,
)

_RecoveryPointStatus = Literal[
    "CREATING", "COMPLETED", "PARTIAL", "DELETING", "EXPIRED", "AVAILABLE", "STOPPED"
]
_RECOVERY_POINT_STATUSES: dict[str, _RecoveryPointStatus] = {
    "CREATING": "CREATING",
    "COMPLETED": "COMPLETED",
    "PARTIAL": "PARTIAL",
    "DELETING": "DELETING",
    "EXPIRED": "EXPIRED",
    "AVAILABLE": "AVAILABLE",
    "STOPPED": "STOPPED",
}


def normalize_backup_vault(
    raw: Mapping[str, Any],
    *,
    account_id: str,
    region: str,
    collected_at: datetime,
    scan_id: str | None = None,
) -> ResourceNode:
    """Normalize one vault from `backup:ListBackupVaults`."""
    timestamp = ensure_aware_utc(collected_at)
    name = str(raw["BackupVaultName"])
    count = raw.get("NumberOfRecoveryPoints")
    typed = BackupVaultProperties(
        vault_name=name,
        kms_key_arn=raw.get("EncryptionKeyArn"),
        locked=bool(raw.get("Locked", False)),
        recovery_point_count=int(count) if count is not None else None,
    )
    return ResourceNode(
        id=aws_id(account_id, region, "backup", "backup-vault", name),
        provider="aws",
        service="backup",
        resource_type="backup-vault",
        account_id=account_id,
        region=region,
        name=name,
        arn=raw.get("BackupVaultArn"),
        tags={},
        properties={},
        typed_properties=typed,
        source_refs=[
            aws_source_ref(
                operation="backup:ListBackupVaults",
                identifier=name,
                collected_at=timestamp,
                scan_id=scan_id,
            )
        ],
        discovered_at=timestamp,
    )


def normalize_backup_recovery_point(
    raw: Mapping[str, Any],
    *,
    account_id: str,
    region: str,
    collected_at: datetime,
    scan_id: str | None = None,
) -> ResourceNode:
    """Normalize one recovery point from `backup:ListRecoveryPointsByBackupVault`.

    The identifier is the recovery point ARN itself: its format differs by
    resource type (an RDS snapshot ARN, an EBS snapshot ARN, a Backup ARN),
    and only the full ARN is unique across them.
    """
    timestamp = ensure_aware_utc(collected_at)
    arn = str(raw["RecoveryPointArn"])
    raw_status = str(raw.get("Status", ""))
    status = _RECOVERY_POINT_STATUSES.get(raw_status)
    if status is None:
        raise ValueError(f"recovery point {arn} has unknown status {raw_status!r}")
    created_at = parse_aws_datetime(raw.get("CreationDate"))
    if created_at is None:
        raise ValueError(f"recovery point {arn} has no creation date")
    size = raw.get("BackupSizeInBytes")
    typed = BackupRecoveryPointProperties(
        recovery_point_arn=arn,
        vault_name=str(raw["BackupVaultName"]),
        protected_resource_arn=str(raw["ResourceArn"]),
        protected_resource_type=str(raw["ResourceType"]),
        status=status,
        created_at=created_at,
        completed_at=parse_aws_datetime(raw.get("CompletionDate")),
        source_vault_arn=raw.get("SourceBackupVaultArn"),
        encrypted=bool(raw.get("IsEncrypted", True)),
        kms_key_arn=raw.get("EncryptionKeyArn"),
        delete_after_days=raw.get("Lifecycle", {}).get("DeleteAfterDays"),
        size_bytes=int(size) if size is not None else None,
    )
    return ResourceNode(
        id=aws_id(account_id, region, "backup", "recovery-point", arn),
        provider="aws",
        service="backup",
        resource_type="recovery-point",
        account_id=account_id,
        region=region,
        name=str(raw.get("ResourceName") or arn.rsplit(":", 1)[-1]),
        arn=arn,
        tags={},
        properties={},
        typed_properties=typed,
        source_refs=[
            aws_source_ref(
                operation="backup:ListRecoveryPointsByBackupVault",
                identifier=arn,
                collected_at=timestamp,
                scan_id=scan_id,
            )
        ],
        discovered_at=timestamp,
    )
