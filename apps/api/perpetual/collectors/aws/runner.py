"""Run every collector across accounts and Regions (spec §11, §76, §97, IMPL_PLAN P2-01).

Input: open `AccountSession`s (primary and optional DR) and a list of collectors.
Output: a `CollectionResult` holding

- one *recorded document* per account, in exactly the shape of a recorded
  fixture in `fixtures/aws/` (`account_id`, `collected_at`, `global`,
  `regions`), ready for the P1b-03 normalizers;
- every `ScanCoverage` record the collectors produced;
- the overall scan status.

Collectors fail independently (spec §97). If one raises an AWS error, the
runner records it as coverage for that collector and moves on; the items other
collectors gathered are kept, and the scan becomes `partial`.

Work plan, for two accounts each scanning one Region:

    primary 111111111111: global pass (IAM, Route 53) + ap-south-1
    dr      222222222222: global pass (IAM, Route 53) + ap-southeast-1

If both targets resolve to the same account (one account, two Regions), the
global pass runs once and each Region once.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]

from perpetual.collectors.aws.protocol import (
    GLOBAL_SCOPE,
    CollectionRecorder,
    CollectorScope,
    ResourceCollector,
    aws_error_code,
)
from perpetual.collectors.aws.session import AccountSession
from perpetual.models.coverage import CoverageStatus, ScanCoverage, ScanStatus

# Coverage statuses that mean a collector did not finish its job. `unsupported`
# is not one of them: a service that does not exist in a Region is a fact about
# the Region, not a failed scan.
FAILED_COVERAGE = frozenset({CoverageStatus.PARTIAL, CoverageStatus.DENIED})


@dataclass(frozen=True)
class CollectionResult:
    """Everything one collection run produced."""

    scan_id: str
    status: ScanStatus
    started_at: datetime
    completed_at: datetime
    documents: dict[str, dict[str, Any]]
    """Recorded documents keyed by account ID, in the `fixtures/aws/` shape."""
    coverage: list[ScanCoverage]
    errors: list[str]
    """One human-readable line per failed operation, for the scan record (spec §76)."""


@dataclass(frozen=True)
class _WorkItem:
    """One collector to run in one account and scope."""

    account: AccountSession
    region: str
    """An AWS Region, or `GLOBAL_SCOPE`."""
    collector: ResourceCollector


def run_collection(
    scan_id: str,
    accounts: Sequence[AccountSession],
    collectors: Sequence[ResourceCollector],
    *,
    now: Callable[[], datetime] | None = None,
) -> CollectionResult:
    """Run `collectors` in every account and Region and gather their output.

    `now` returns the current time; tests pass a fixed clock so coverage
    timestamps are predictable.
    """
    clock = now if now is not None else _utc_now
    started_at = clock()

    documents: dict[str, dict[str, Any]] = {}
    coverage: list[ScanCoverage] = []
    errors: list[str] = []

    for item in plan_work(accounts, collectors):
        recorder = CollectionRecorder(
            scan_id=scan_id,
            account=item.account,
            region=item.region,
            service=item.collector.service,
            now=clock,
        )
        _run_one(item, recorder)

        document = documents.setdefault(
            item.account.account_id,
            _empty_document(item.account.account_id, started_at),
        )
        _merge_sections(document, item.region, recorder.sections)
        coverage.extend(recorder.coverage)
        errors.extend(_error_lines(recorder.coverage))

    return CollectionResult(
        scan_id=scan_id,
        status=scan_status(coverage),
        started_at=started_at,
        completed_at=clock(),
        documents=documents,
        coverage=coverage,
        errors=errors,
    )


def plan_work(
    accounts: Sequence[AccountSession],
    collectors: Sequence[ResourceCollector],
) -> list[_WorkItem]:
    """Decide which collector runs where, without duplicates.

    Global collectors run once per account. Regional collectors run in each of
    the account's scanned Regions plus their `extra_regions`. When two targets
    are the same account, their Regions are combined.
    """
    regions_by_account: dict[str, list[str]] = {}
    session_by_account: dict[str, AccountSession] = {}
    for account in accounts:
        session_by_account.setdefault(account.account_id, account)
        regions = regions_by_account.setdefault(account.account_id, [])
        for region in account.target.regions:
            if region not in regions:
                regions.append(region)

    work: list[_WorkItem] = []
    for account_id, scanned_regions in regions_by_account.items():
        account = session_by_account[account_id]
        for collector in collectors:
            if collector.scope is CollectorScope.GLOBAL:
                work.append(_WorkItem(account, GLOBAL_SCOPE, collector))
                continue
            collector_regions = list(scanned_regions)
            for extra in collector.extra_regions:
                if extra not in collector_regions:
                    collector_regions.append(extra)
            for region in collector_regions:
                work.append(_WorkItem(account, region, collector))
    return work


def scan_status(coverage: Sequence[ScanCoverage]) -> ScanStatus:
    """The overall scan status from its coverage records (spec §76, §97).

    - `completed`: every operation finished (or the service is unsupported there).
    - `partial`: at least one operation failed, but something succeeded.
    - `failed`: nothing was collected successfully, or nothing ran at all.
    """
    if not coverage:
        return ScanStatus.FAILED
    failed = [record for record in coverage if record.status in FAILED_COVERAGE]
    if not failed:
        return ScanStatus.COMPLETED
    if len(failed) == len(coverage):
        return ScanStatus.FAILED
    return ScanStatus.PARTIAL


def _run_one(item: _WorkItem, recorder: CollectionRecorder) -> None:
    """Run one collector, turning an escaped AWS error into a coverage record.

    `list_pages` already records its own errors. This catches errors from calls
    a collector makes directly (e.g. a detail `describe_*`), so one failing
    collector never stops the others (spec §97). Non-AWS exceptions are bugs and
    are allowed to propagate.
    """
    started_at = recorder.now()
    try:
        item.collector.collect(recorder)
    except (ClientError, BotoCoreError) as error:
        recorder.record_coverage(
            operation="collect",
            operation_family="collector",
            started_at=started_at,
            error_code=aws_error_code(error),
            pagination_complete=None,
        )


def _empty_document(account_id: str, collected_at: datetime) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "collected_at": collected_at.isoformat(),
        "global": {},
        "regions": {},
    }


def _merge_sections(
    document: dict[str, Any],
    region: str,
    sections: dict[str, list[dict[str, Any]]],
) -> None:
    """Add a recorder's sections under `global` or `regions[region]`."""
    if region == GLOBAL_SCOPE:
        target: dict[str, list[dict[str, Any]]] = document["global"]
    else:
        target = document["regions"].setdefault(region, {})
    for section, items in sections.items():
        target.setdefault(section, []).extend(items)


def _error_lines(coverage: Sequence[ScanCoverage]) -> list[str]:
    lines: list[str] = []
    for record in coverage:
        if record.status not in FAILED_COVERAGE:
            continue
        codes = ", ".join(record.error_codes) or "unknown error"
        operation = ", ".join(record.checked_attributes)
        lines.append(
            f"{record.service} {operation} in {record.account_id}/{record.region}: "
            f"{record.status} ({codes})"
        )
    return lines


def _utc_now() -> datetime:
    return datetime.now(UTC)
