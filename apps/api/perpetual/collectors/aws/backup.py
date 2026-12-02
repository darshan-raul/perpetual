"""AWS Backup collector (IMPL_PLAN P2-04b, spec §8, §51).

A recovery point can restore a database or volume in the DR Region only if it
is stored in a vault *in* that Region (a cross-Region copy) and its key works
there. Its creation time bounds the RPO of a restore from it. Calls, per
account and Region:

    ListBackupVaults                                (paginated) -> backup_vaults
    ListRecoveryPointsByBackupVault   per vault     (paginated) -> backup_recovery_points

Backup plans (schedules and copy rules) are not collected yet: no model or
rule consumes them before the RPO estimators (P8-01), which read the
recovery points themselves.
"""

from __future__ import annotations

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope


class BackupCollector:
    """Reads AWS Backup vaults and the recovery points stored in them."""

    service = "backup"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        backup = recorder.client("backup")
        vaults = recorder.list_pages(
            backup, "list_backup_vaults", "BackupVaultList", section="backup_vaults"
        )
        for vault in vaults:
            name = str(vault["BackupVaultName"])
            recorder.list_pages(
                backup,
                "list_recovery_points_by_backup_vault",
                "RecoveryPoints",
                section="backup_recovery_points",
                operation_family="detail",
                identities=[str(vault.get("BackupVaultArn") or name)],
                BackupVaultName=name,
            )
