"""What a collector is, and the recorder it writes into (spec §11, §76.1, IMPL_PLAN P2-01).

A collector reads one AWS service in one account and one Region (or once per
account, for global services). It does not normalize anything. It stores the
raw API response items in named *sections*, the same sections a recorded
fixture in `fixtures/aws/` uses (`vpcs`, `ecs_services`, `iam_roles`, ...), so
the P1b-03 normalizers read live scans and recorded fixtures identically.

For every API operation it performs, the collector also produces a
`ScanCoverage` record: what was checked, whether every page arrived, and which
error codes came back. Coverage is what later lets the engine tell "checked and
absent" from "never checked" (spec §76.1).

Example collector (the real ones arrive in P2-02 onwards):

    class VpcCollector:
        service = "ec2"
        scope = CollectorScope.REGIONAL
        extra_regions = ()

        def collect(self, recorder: CollectionRecorder) -> None:
            ec2 = recorder.client("ec2")
            recorder.list_pages(ec2, "describe_vpcs", "Vpcs", section="vpcs")
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-untyped]

from perpetual.collectors.aws.session import GLOBAL_REGION, AccountSession
from perpetual.models.coverage import CoverageStatus, ScanCoverage

GLOBAL_SCOPE = "global"
"""The `region` value of coverage records and fixture sections for global services."""

# Error codes AWS returns when the caller lacks permission. They become `denied`
# coverage: the resource may exist, we were just not allowed to look (spec §76.1).
DENIED_ERROR_CODES = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "AuthorizationError",
        "UnauthorizedOperation",
        "UnauthorizedException",
    }
)

# Error codes meaning the service or operation is not available to this account
# or Region (not opted in, not launched there). They become `unsupported`.
UNSUPPORTED_ERROR_CODES = frozenset(
    {
        "OptInRequired",
        "SubscriptionRequiredException",
        "UnsupportedOperation",
        "InvalidAction",
    }
)


class CollectorScope(StrEnum):
    """Where a collector runs."""

    REGIONAL = "regional"
    """Once per scanned Region, plus any `extra_regions`."""
    GLOBAL = "global"
    """Once per account, through `us-east-1` (IAM, Route 53)."""


class ResourceCollector(Protocol):
    """One AWS service's collector.

    `Protocol` means any class with these attributes and this method counts as a
    collector; it does not need to inherit from anything.
    """

    service: str
    """Short name used in coverage records, e.g. "ec2", "ecs", "route53"."""
    scope: CollectorScope
    extra_regions: tuple[str, ...]
    """Regions to read even when not scanned, e.g. ACM in `us-east-1` (§11)."""

    def collect(self, recorder: CollectionRecorder) -> None:
        """Read the service and store raw items and coverage in `recorder`."""
        ...


class CollectionRecorder:
    """Collects raw items and coverage for one collector in one account and scope.

    The runner creates one recorder per (collector, account, Region) and passes it
    to `collect`. The collector calls `list_pages` for paginated list/describe
    operations and `add_items` for anything it fetched itself (detail calls).
    """

    def __init__(
        self,
        *,
        scan_id: str,
        account: AccountSession,
        region: str,
        service: str,
        now: Callable[[], datetime],
    ) -> None:
        self.scan_id = scan_id
        self.account = account
        self.region = region
        """An AWS Region, or `GLOBAL_SCOPE` for a global collector."""
        self.service = service
        self.now = now
        self.sections: dict[str, list[dict[str, Any]]] = {}
        self.coverage: list[ScanCoverage] = []

    def client(self, service: str, region: str | None = None) -> Any:
        """A boto3 client for this recorder's account and Region.

        Global collectors get a `us-east-1` client, where most global services
        answer. `region` overrides that for services pinned elsewhere, e.g. the
        ARC routing-control and readiness APIs, which only answer in `us-west-2`.
        """
        if region is not None:
            return self.account.client(service, region)
        client_region = GLOBAL_REGION if self.region == GLOBAL_SCOPE else self.region
        return self.account.client(service, client_region)

    def add_items(self, section: str, items: list[dict[str, Any]]) -> None:
        """Append raw API items to a fixture section, creating it on first use."""
        self.sections.setdefault(section, []).extend(items)

    def list_pages(
        self,
        client: Any,
        operation: str,
        result_key: str,
        *,
        section: str | None,
        operation_family: str = "inventory",
        identities: Sequence[str] = (),
        **parameters: Any,
    ) -> list[Any]:
        """Run a paginated AWS operation, store every item, and record coverage.

        `operation` is the boto3 method name (`describe_vpcs`) and `result_key`
        the response field holding the items (`Vpcs`). boto3's paginator follows
        `NextToken`/`Marker` for us; we keep each page as it arrives.

        AWS errors are recorded, not raised: a page that fails keeps the items
        already received, and the coverage record says the inventory is
        incomplete, so nothing can be confirmed absent from it (spec §76.1).
        Returns the items received, which the collector may use for detail calls.

        `section=None` returns the items without storing them, for list calls
        that return bare ARNs to describe in a second call (e.g. ECS).

        `identities` names the resources this call is scoped to (for example the
        load balancer whose listeners are listed); it goes into the coverage
        record's `checked_identities`.
        """
        started_at = self.now()
        items: list[Any] = []
        error_code: str | None = None
        try:
            paginator = client.get_paginator(operation)
            for page in paginator.paginate(**parameters):
                items.extend(page.get(result_key, []))
        except (ClientError, BotoCoreError) as error:
            error_code = aws_error_code(error)

        if section is not None:
            self.add_items(section, items)
        self.record_coverage(
            operation=operation,
            operation_family=operation_family,
            started_at=started_at,
            error_code=error_code,
            pagination_complete=error_code is None,
            identities=identities,
        )
        return items

    def call(
        self,
        client: Any,
        operation: str,
        *,
        identities: Sequence[str],
        operation_family: str = "detail",
        none_error_codes: frozenset[str] = frozenset(),
        **parameters: Any,
    ) -> dict[str, Any] | None:
        """Run one non-paginated AWS operation and record its coverage.

        Used for detail lookups such as `describe_tags` or
        `describe_target_health`. Returns the response, or None when the call
        failed. None means "not known": the collector must then leave the
        detail out of the raw item, so the normalizer marks it unknown instead
        of reading it as empty (spec §30, §76.1).

        `none_error_codes` are errors that mean "not configured" rather than
        "failed", e.g. S3's `ReplicationConfigurationNotFoundError`. They return
        an empty response with complete coverage: a successful answer of "none".
        The `ResponseMetadata` boto3 adds to every response is dropped, since it
        describes the HTTP request, not the resource.
        """
        started_at = self.now()
        response: dict[str, Any] | None = None
        error_code: str | None = None
        try:
            response = dict(getattr(client, operation)(**parameters))
            response.pop("ResponseMetadata", None)
        except (ClientError, BotoCoreError) as error:
            error_code = aws_error_code(error)
            if error_code in none_error_codes:
                response = {}
                error_code = None

        self.record_coverage(
            operation=operation,
            operation_family=operation_family,
            started_at=started_at,
            error_code=error_code,
            pagination_complete=None,
            identities=identities,
        )
        return response

    def record_item_failures(
        self,
        operation: str,
        failures: Sequence[dict[str, Any]],
        *,
        arn_key: str = "arn",
        reason_key: str = "reason",
    ) -> None:
        """Record failures a batch describe call returned inside a successful response.

        Some APIs (ECS `Describe*`) answer HTTP 200 with a `failures` list for
        ARNs they could not describe. That is a successful list with a failed
        detail, which spec §76.1 calls partial, so it gets its own record.
        """
        if not failures:
            return
        reasons = sorted({str(failure.get(reason_key) or "unknown") for failure in failures})
        identities = [str(failure[arn_key]) for failure in failures if failure.get(arn_key)]
        self.record_coverage(
            operation=operation,
            operation_family="detail",
            started_at=self.now(),
            error_code=f"ItemFailures:{','.join(reasons)}",
            pagination_complete=None,
            identities=identities,
        )

    def record_coverage(
        self,
        *,
        operation: str,
        operation_family: str,
        started_at: datetime,
        error_code: str | None,
        pagination_complete: bool | None,
        identities: Sequence[str] = (),
    ) -> ScanCoverage:
        """Add one coverage record for `operation`, classified from its error code."""
        status = coverage_status_for(error_code)
        record = ScanCoverage(
            id=self._coverage_id(operation),
            account_id=self.account.account_id,
            region=self.region,
            service=self.service,
            operation_family=operation_family,
            status=status,
            started_at=started_at,
            completed_at=self.now(),
            pagination_complete=pagination_complete,
            error_codes=[error_code] if error_code is not None else [],
            checked_identities=sorted(set(identities)),
            checked_attributes=[operation],
        )
        self.coverage.append(record)
        return record

    def _coverage_id(self, operation: str) -> str:
        base = f"{self.scan_id}/{self.account.account_id}/{self.region}/{self.service}/{operation}"
        # A collector may call the same operation twice (e.g. once per cluster);
        # number the repeats so every record keeps a unique ID.
        # Count exact matches only, so `describe_vpcs` never counts a different
        # operation whose name merely starts the same way.
        repeats = 0
        for record in self.coverage:
            if record.id == base or record.id.startswith(f"{base}#"):
                repeats += 1
        return base if repeats == 0 else f"{base}#{repeats + 1}"


def aws_error_code(error: ClientError | BotoCoreError) -> str:
    """The AWS error code (`AccessDenied`, `Throttling`, ...) or the botocore error name."""
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code") or "ClientError")
    return type(error).__name__


def coverage_status_for(error_code: str | None) -> CoverageStatus:
    """Map an operation's outcome to a coverage status (spec §76.1).

    No error is `complete`. Permission errors are `denied`, and services that do
    not exist for this account or Region are `unsupported`. Everything else
    (throttling after all retries, timeouts, interrupted pagination) is
    `partial`: we may hold some items, but cannot claim we saw all of them.

    `EndpointConnectionError` is deliberately `partial`, not `unsupported`: a
    missing endpoint usually means the service is not offered in the Region,
    but a network failure looks the same, and only the conservative reading is
    safe.
    """
    if error_code is None:
        return CoverageStatus.COMPLETE
    if error_code in DENIED_ERROR_CODES:
        return CoverageStatus.DENIED
    if error_code in UNSUPPORTED_ERROR_CODES:
        return CoverageStatus.UNSUPPORTED
    return CoverageStatus.PARTIAL
