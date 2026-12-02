"""Collector protocol, sessions, pagination coverage and the runner (`P2-01`, spec §11, §76.1, §97).

Every test runs in-process: `moto` (`@mock_aws`) fakes AWS for the happy paths,
and `botocore.stub.Stubber` injects the exact errors we need (spec §90.1). No
network, no real credentials.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from botocore.exceptions import ClientError  # type: ignore[import-untyped]
from botocore.stub import Stubber  # type: ignore[import-untyped]
from moto import mock_aws

from perpetual.collectors.aws import (
    GLOBAL_SCOPE,
    AccountRole,
    AccountSession,
    AccountTarget,
    CollectionRecorder,
    CollectorScope,
    botocore_client_config,
    coverage_status_for,
    open_account_session,
    plan_work,
    run_collection,
    scan_status,
)
from perpetual.config import load_config
from perpetual.models.coverage import CoverageStatus, ScanStatus
from perpetual.normalization.aws import import_aws_fixture_dict

_MOTO_ACCOUNT = "123456789012"  # the account ID moto reports for every caller
_PRIMARY_REGION = "ap-south-1"
_DR_REGION = "ap-southeast-1"
_RETRIES = load_config().limits.aws_retries


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """moto needs some credentials in the environment; never real ones."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _fixed_clock() -> Iterator[datetime]:
    moment = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
    while True:
        yield moment
        moment += timedelta(seconds=1)


def _clock() -> Any:
    ticks = _fixed_clock()
    return lambda: next(ticks)


def _primary_target(*regions: str) -> AccountTarget:
    return AccountTarget(AccountRole.PRIMARY, regions or (_PRIMARY_REGION,))


# --- Collectors used by the tests ---------------------------------------------


class VpcCollector:
    """A minimal real collector: one paginated EC2 call into the `vpcs` section."""

    service = "ec2"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        ec2 = recorder.client("ec2")
        recorder.list_pages(ec2, "describe_vpcs", "Vpcs", section="vpcs")


class IamRoleCollector:
    """A global collector: runs once per account through us-east-1."""

    service = "iam"
    scope = CollectorScope.GLOBAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        iam = recorder.client("iam")
        recorder.list_pages(iam, "list_roles", "Roles", section="iam_roles")


class CertificateCollector:
    """A regional collector that must also read us-east-1 (ACM for CloudFront, §11)."""

    service = "acm"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ("us-east-1",)

    def collect(self, recorder: CollectionRecorder) -> None:
        acm = recorder.client("acm")
        recorder.list_pages(
            acm, "list_certificates", "CertificateSummaryList", section="acm_certificates"
        )


class DeniedDetailCollector:
    """Raises an AWS error from a direct (non-paginated) call, like a denied detail lookup."""

    service = "rds"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "not allowed"}},
            "DescribeDBInstances",
        )


# --- Sessions -----------------------------------------------------------------


@mock_aws
def test_open_account_session_resolves_account_and_sets_retry_config() -> None:
    account = open_account_session(_primary_target(), _RETRIES)

    assert account.account_id == _MOTO_ACCOUNT
    client = account.client("ec2", _PRIMARY_REGION)
    assert client.meta.region_name == _PRIMARY_REGION
    # Throttling is retried by botocore with the configured mode and attempts (§97).
    # `max_attempts` in our config counts the first call too (10 calls, not 11).
    assert client.meta.config.retries == {
        "mode": _RETRIES.mode,
        "total_max_attempts": _RETRIES.max_attempts,
    }
    assert "perpetual-scan" in client.meta.config.user_agent_extra


@mock_aws
def test_open_account_session_assumes_role_with_external_id() -> None:
    requests: list[dict[str, Any]] = []

    def recording_factory(**kwargs: Any) -> Any:
        session = boto3.Session(**kwargs)
        session.events.register(
            "provide-client-params.sts.AssumeRole",
            lambda params, **_: requests.append(dict(params)),
        )
        return session

    target = AccountTarget(
        AccountRole.DR,
        (_DR_REGION,),
        role_arn=f"arn:aws:iam::{_MOTO_ACCOUNT}:role/perpetual-readonly",
        external_id="ext-123",
    )
    account = open_account_session(target, _RETRIES, session_factory=recording_factory)

    assert account.account_id == _MOTO_ACCOUNT
    assert requests == [
        {
            "RoleArn": f"arn:aws:iam::{_MOTO_ACCOUNT}:role/perpetual-readonly",
            "RoleSessionName": "perpetual-readonly-scan",
            "ExternalId": "ext-123",
        }
    ]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"regions": ()}, "at least one Region"),
        ({"regions": ("ap-south-1", "ap-south-1")}, "Region twice"),
        ({"regions": ("ap-south-1",), "external_id": "x"}, "only meaningful together"),
    ],
)
def test_account_target_rejects_invalid_input(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        AccountTarget(AccountRole.PRIMARY, **kwargs)


# --- Pagination and coverage --------------------------------------------------


def _offline_account(*regions: str) -> AccountSession:
    """An account session that never needs to reach AWS (clients are stubbed)."""
    session = boto3.Session(region_name=_PRIMARY_REGION)
    return AccountSession(
        target=_primary_target(*regions),
        account_id=_MOTO_ACCOUNT,
        session=session,
        client_config=botocore_client_config(_RETRIES),
    )


def _recorder(account: AccountSession, region: str = _PRIMARY_REGION) -> CollectionRecorder:
    return CollectionRecorder(
        scan_id="scan-1", account=account, region=region, service="ec2", now=_clock()
    )


def test_interrupted_pagination_keeps_items_but_is_never_complete() -> None:
    account = _offline_account()
    ec2 = account.client("ec2", _PRIMARY_REGION)
    recorder = _recorder(account)

    with Stubber(ec2) as stubber:
        stubber.add_response(
            "describe_vpcs",
            {"Vpcs": [{"VpcId": "vpc-1"}], "NextToken": "page-2"},
        )
        stubber.add_client_error("describe_vpcs", service_error_code="Throttling")
        items = recorder.list_pages(ec2, "describe_vpcs", "Vpcs", section="vpcs")

    # The first page is kept: successful facts are published even when coverage fails.
    assert items == [{"VpcId": "vpc-1"}]
    assert recorder.sections == {"vpcs": [{"VpcId": "vpc-1"}]}
    # But an interrupted page sequence is never complete inventory (§76.1).
    [record] = recorder.coverage
    assert record.status is CoverageStatus.PARTIAL
    assert record.pagination_complete is False
    assert record.error_codes == ["Throttling"]
    assert not record.is_authoritative


def test_denied_first_page_records_denied_coverage_and_no_items() -> None:
    account = _offline_account()
    ec2 = account.client("ec2", _PRIMARY_REGION)
    recorder = _recorder(account)

    with Stubber(ec2) as stubber:
        stubber.add_client_error("describe_vpcs", service_error_code="UnauthorizedOperation")
        items = recorder.list_pages(ec2, "describe_vpcs", "Vpcs", section="vpcs")

    assert items == []
    [record] = recorder.coverage
    assert record.status is CoverageStatus.DENIED
    assert record.error_codes == ["UnauthorizedOperation"]
    assert record.id == f"scan-1/{_MOTO_ACCOUNT}/{_PRIMARY_REGION}/ec2/describe_vpcs"


def test_repeated_operation_gets_distinct_coverage_ids() -> None:
    account = _offline_account()
    ec2 = account.client("ec2", _PRIMARY_REGION)
    recorder = _recorder(account)

    with Stubber(ec2) as stubber:
        stubber.add_response("describe_vpcs", {"Vpcs": []})
        stubber.add_response("describe_vpcs", {"Vpcs": []})
        recorder.list_pages(ec2, "describe_vpcs", "Vpcs", section="vpcs")
        recorder.list_pages(ec2, "describe_vpcs", "Vpcs", section="vpcs")

    ids = [record.id for record in recorder.coverage]
    assert len(set(ids)) == 2
    assert all(record.status is CoverageStatus.COMPLETE for record in recorder.coverage)


@pytest.mark.parametrize(
    ("error_code", "status"),
    [
        (None, CoverageStatus.COMPLETE),
        ("AccessDeniedException", CoverageStatus.DENIED),
        ("OptInRequired", CoverageStatus.UNSUPPORTED),
        ("Throttling", CoverageStatus.PARTIAL),
        # Could be "no such service here" or a network failure: stay conservative.
        ("EndpointConnectionError", CoverageStatus.PARTIAL),
    ],
)
def test_coverage_status_for_error_codes(error_code: str | None, status: CoverageStatus) -> None:
    assert coverage_status_for(error_code) is status


def test_global_recorder_uses_us_east_1_client() -> None:
    recorder = _recorder(_offline_account(), region=GLOBAL_SCOPE)
    # A regional service shows the Region directly. (IAM and Route 53 clients
    # report "aws-global": botocore maps them to the partition-wide endpoint.)
    assert recorder.client("ec2").meta.region_name == "us-east-1"


# --- Work planning ------------------------------------------------------------


def test_plan_runs_global_once_per_account_and_adds_extra_regions() -> None:
    primary = _offline_account(_PRIMARY_REGION)
    # The DR target is the same account in another Region: one global pass only.
    dr = AccountSession(
        target=AccountTarget(AccountRole.DR, (_DR_REGION, _PRIMARY_REGION)),
        account_id=primary.account_id,
        session=primary.session,
        client_config=primary.client_config,
    )

    work = plan_work([primary, dr], [IamRoleCollector(), CertificateCollector()])
    placements = [(item.collector.service, item.region) for item in work]

    assert placements == [
        ("iam", GLOBAL_SCOPE),
        ("acm", _PRIMARY_REGION),
        ("acm", _DR_REGION),
        ("acm", "us-east-1"),
    ]


# --- Running a scan -----------------------------------------------------------


@mock_aws
def test_run_collection_builds_importable_documents_and_completes() -> None:
    boto3.client("ec2", region_name=_PRIMARY_REGION).create_vpc(CidrBlock="10.10.0.0/16")
    account = open_account_session(_primary_target(), _RETRIES)

    result = run_collection("scan-1", [account], [VpcCollector(), IamRoleCollector()], now=_clock())

    assert result.status is ScanStatus.COMPLETED
    assert result.errors == []
    document = result.documents[_MOTO_ACCOUNT]
    assert set(document) == {"account_id", "collected_at", "global", "regions"}
    assert "iam_roles" in document["global"]
    cidrs = {vpc["CidrBlock"] for vpc in document["regions"][_PRIMARY_REGION]["vpcs"]}
    assert "10.10.0.0/16" in cidrs

    # The live document feeds the same P1b-03 normalizers as a recorded fixture.
    imported = import_aws_fixture_dict(document, scan_id="scan-1")
    assert imported.account_id == _MOTO_ACCOUNT
    assert imported.counts_by_type.get("ec2/vpc", 0) == len(cidrs)


@mock_aws
def test_one_failing_collector_makes_the_scan_partial_and_keeps_the_rest() -> None:
    account = open_account_session(_primary_target(), _RETRIES)

    result = run_collection(
        "scan-1", [account], [VpcCollector(), DeniedDetailCollector()], now=_clock()
    )

    # Spec §97: one collector's failure never throws away the others' discovery.
    assert result.status is ScanStatus.PARTIAL
    assert "vpcs" in result.documents[_MOTO_ACCOUNT]["regions"][_PRIMARY_REGION]
    denied = [r for r in result.coverage if r.status is CoverageStatus.DENIED]
    assert [(r.service, r.operation_family, r.error_codes) for r in denied] == [
        ("rds", "collector", ["AccessDenied"])
    ]
    assert result.errors == [
        f"rds collect in {_MOTO_ACCOUNT}/{_PRIMARY_REGION}: denied (AccessDenied)"
    ]


def test_scan_status_failed_when_nothing_succeeded_or_nothing_ran() -> None:
    account = _offline_account()
    recorder = _recorder(account)
    started = recorder.now()
    recorder.record_coverage(
        operation="describe_vpcs",
        operation_family="inventory",
        started_at=started,
        error_code="AccessDenied",
        pagination_complete=False,
    )

    assert scan_status(recorder.coverage) is ScanStatus.FAILED
    assert scan_status([]) is ScanStatus.FAILED


def test_unsupported_service_does_not_make_the_scan_partial() -> None:
    account = _offline_account()
    recorder = _recorder(account)
    for code in (None, "OptInRequired"):
        recorder.record_coverage(
            operation="describe_vpcs",
            operation_family="inventory",
            started_at=recorder.now(),
            error_code=code,
            pagination_complete=code is None,
        )

    assert scan_status(recorder.coverage) is ScanStatus.COMPLETED
